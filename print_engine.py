import os
import uuid
import shutil
import logging
import subprocess
import threading
import win32print
import win32com.client
import pythoncom  # 必须导入，用于在子线程中初始化和注销 COM 组件
from pathlib import Path
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont

from pipeline import ProcessResult
from settings import IMAGE_SUFFIXES, OFFICE_SUFFIXES, TEXT_SUFFIXES

# ==========================================
# 日志与全局配置
# ==========================================
log = logging.getLogger("print_engine")


def _disable_macros(app) -> None:
    """【安全加固】打开客户文档前强制禁用宏（msoAutomationSecurityForceDisable = 3）。"""
    try:
        app.AutomationSecurity = 3
    except Exception:
        pass


def query_printer_jobs(printer_name: str) -> int | None:
    """【作业队列观测】返回指定打印机当前队列中的作业数；查询失败返回 None。

    仅作为 SumatraPDF 提交成功后的补充观测（日志记录），避免把查询时序差异
    误判为打印失败。真正“已出纸”仍以打印机队列清空与硬件状态为准。
    """
    try:
        handle = win32print.OpenPrinter(printer_name)
        try:
            jobs = win32print.EnumJobs(handle, 0, 99, 1)
            return len(jobs)
        finally:
            win32print.ClosePrinter(handle)
    except Exception:
        return None


def _find_text_font(size: int = 28):
    """寻找可用的中文 TrueType 字体（Windows 常见字体优先）。"""
    windir = os.environ.get("WINDIR", r"C:\Windows")
    candidates = [
        Path(windir) / "Fonts" / "msyh.ttc",
        Path(windir) / "Fonts" / "simhei.ttf",
        Path(windir) / "Fonts" / "simsun.ttc",
        Path(windir) / "Fonts" / "arial.ttf",
    ]
    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
    return None


class _InterProcessLock:
    """【跨进程互斥】进程内用 threading.Lock，跨进程用 Windows 命名互斥量。

    同一登录会话内的 GUI 与后台监控进程共享同一个命名互斥量，保证任意时刻只有一个进程在操作
    Office COM 与打印机；非 Windows 或缺少 pywin32 时自动退化为进程内锁。
    """
    def __init__(self, name: str = "Local\\AIPrintShop_PrintMutex", timeout_ms: int = 5 * 60 * 1000):
        self._name = name
        self._timeout_ms = timeout_ms
        self._thread_lock = threading.Lock()
        self._handle = None

    def __enter__(self):
        self._thread_lock.acquire()
        try:
            import win32api
            import win32event
        except ImportError:
            return self
        try:
            self._handle = win32event.CreateMutex(None, False, self._name)
            result = win32event.WaitForSingleObject(self._handle, self._timeout_ms)
            if result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
                raise TimeoutError("等待其他进程释放打印互斥量超时")
        except Exception:
            if self._handle is not None:
                try:
                    win32api.CloseHandle(self._handle)
                except Exception:
                    pass
                self._handle = None
            self._thread_lock.release()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._handle is not None:
            try:
                import win32api
                import win32event
                win32event.ReleaseMutex(self._handle)
                win32api.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        self._thread_lock.release()
        return False

def _get_real_desktop_path() -> Path:
    r"""
    【作用】获取真实的桌面路径。
    【避坑点】Windows 如果开启了 OneDrive 同步，桌面路径会变成 C:\Users\xxx\OneDrive\Desktop。
    直接写死 ~/Desktop 会导致文件复制失败，必须去查 Windows 的注册表。
    """
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
            return Path(os.path.expandvars(value))
    except Exception:
        # 兜底方案：如果读注册表失败，则返回默认的桌面路径
        return Path(os.path.expanduser("~")) / "Desktop"


class PrintEngine:
    """
    【核心引擎类】双轨制打印引擎。
    核心职责：
    1. 统一格式归一化：把图片、Word、Excel、PPT 全转成临时 PDF。
    2. 环境探测：判断是否有实体打印机、是否有 SumatraPDF。
    3. 双轨执行：模式 A（无实体机降级存桌面） / 模式 B（真实静默打印）。
    4. 阶梯降级：当硬件不支持彩印/双面时，逐级降级重试。
    """
    def __init__(self, preferred_printer: str | None = None):
        # 0. 用户指定的打印机（优先级高于系统默认打印机）
        self.preferred_printer = preferred_printer or None

        # 1. 初始化真实桌面路径（用于模式 A 的降级输出）
        self.desktop_path = _get_real_desktop_path()
        
        # 2. 初始化临时文件夹（用于存放统一转换后的中间 PDF）
        self.temp_dir = Path(os.environ.get("TEMP", "C:\\Temp")) / "AI_Print_Temp"
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        # 3. 虚拟打印机黑名单（用于区分实体机和虚拟打印机，防止把 PDF 虚拟打印机当成实体机）
        self.virtual_printer_keywords = ["PDF", "XPS", "OneNote", "Fax", "虚拟"]

        # 4. 寻找 SumatraPDF 的安装路径（模式 B 真实静默打印的必备工具）
        self.sumatra_path = self._find_sumatra()

        # 5. 进程内 + 跨进程互斥锁：串行化 Office COM 转换与真实打印，避免多线程/多进程冲突
        self._lock = _InterProcessLock()

    def set_preferred_printer(self, printer_name: str | None) -> None:
        """更新用户指定的打印机（None 表示自动：优先系统默认打印机）。"""
        self.preferred_printer = printer_name or None

    # ==========================================
    # 第一层：环境探测
    # ==========================================
    def _is_virtual_printer(self, printer_name: str) -> bool:
        """判断打印机名是否命中虚拟打印机黑名单。"""
        return any(keyword.lower() in printer_name.lower() for keyword in self.virtual_printer_keywords)

    def _probe_physical_printer(self, printer_override: str | None = None) -> str | None:
        """【探测实体打印机】优先本次指定打印机 → 用户设置打印机 → 系统默认 → 枚举本地+网络打印机。"""
        if printer_override and not self._is_virtual_printer(printer_override):
            log.info(f"[Engine] 使用本次指定的打印机: {printer_override}")
            return printer_override
        if self.preferred_printer and not self._is_virtual_printer(self.preferred_printer):
            log.info(f"[Engine] 使用设置指定的打印机: {self.preferred_printer}")
            return self.preferred_printer

        try:
            default_name = win32print.GetDefaultPrinter()
            if default_name and not self._is_virtual_printer(default_name):
                log.info(f"[Engine] 使用系统默认打印机: {default_name}")
                return default_name
        except Exception as e:
            log.debug(f"[Engine] 获取默认打印机失败，回退枚举: {e}")

        try:
            # PRINTER_ENUM_LOCAL(2) | PRINTER_ENUM_CONNECTIONS(4)：同时覆盖本地与网络打印机
            flags = getattr(win32print, "PRINTER_ENUM_LOCAL", 2) | getattr(win32print, "PRINTER_ENUM_CONNECTIONS", 4)
            printers = win32print.EnumPrinters(flags)
            for p in printers:
                printer_name = p[2]
                if not self._is_virtual_printer(printer_name):
                    log.info(f"[Engine] 探测到可用实体打印机: {printer_name}")
                    return printer_name
        except Exception as e:
            log.error(f"[Engine] 枚举打印机失败: {e}")
        return None

    def _find_sumatra(self) -> str | None:
        """【寻找 SumatraPDF】在常见的安装路径下寻找这个极简的 PDF 阅读器（支持完美的命令行静默打印）。"""
        common_paths = [
            r"C:\Program Files\SumatraPDF\SumatraPDF.exe",
            r"C:\Program Files (x86)\SumatraPDF\SumatraPDF.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\SumatraPDF\SumatraPDF.exe")
        ]
        for path in common_paths:
            if os.path.exists(path):
                return path
        return None

    # ==========================================
    # 第二层：统一格式归一化（全部转为 PDF）
    # ==========================================
    def _img_to_pdf(self, img_path: str, out_pdf_path: str):
        """【图片转 PDF】利用 Pillow 库，将图片静默渲染为 PDF 格式（支持 jpg/png/bmp/webp/gif/tiff）。"""
        log.info(f"[Normalize] 正在将图片转换为 PDF: {Path(img_path).name}")
        with Image.open(img_path) as img:
            # 坑点：PDF 不支持透明通道（RGBA），如果是 PNG 必须强制转为 RGB
            if img.mode in ("RGBA", "P", "LA", "CMYK"):
                img = img.convert("RGB")
            img.save(out_pdf_path, "PDF", resolution=100.0)

    def _text_to_pdf(self, text_path: str, out_pdf_path: str):
        """【文本转 PDF】读取纯文本/日志/网页源码，按 A4 分页渲染为 PDF（支持中文）。"""
        log.info(f"[Normalize] 正在将文本转换为 PDF: {Path(text_path).name}")
        data = Path(text_path).read_bytes()
        text = None
        for encoding in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = data.decode("utf-8", errors="ignore")

        font = _find_text_font(28)
        if font is None:
            raise ValueError("未找到可用字体，无法将文本转换为 PDF")
        scratch = Image.new("RGB", (10, 10), "white")
        draw = ImageDraw.Draw(scratch)

        page_w, page_h = 1240, 1754  # A4 @ 150 DPI
        margin, line_h = 80, 42
        max_width = page_w - margin * 2
        max_lines = (page_h - margin * 2) // line_h
        max_pages = 500

        lines: list[str] = []
        for raw_line in (text.replace("\t", "    ").splitlines() or [""]):
            if not raw_line:
                lines.append("")
                continue
            current = ""
            for ch in raw_line:
                if draw.textlength(current + ch, font=font) > max_width:
                    lines.append(current)
                    current = ch
                else:
                    current += ch
            lines.append(current)
        if not lines:
            lines = [""]

        page_count = (len(lines) + max_lines - 1) // max_lines
        if page_count > max_pages:
            raise ValueError(f"文本过长（超过 {max_pages} 页上限），无法转换")

        pages: list[Image.Image] = []
        for page_idx in range(page_count):
            img = Image.new("RGB", (page_w, page_h), "white")
            d = ImageDraw.Draw(img)
            chunk = lines[page_idx * max_lines:(page_idx + 1) * max_lines]
            for i, line in enumerate(chunk):
                d.text((margin, margin + i * line_h), line, fill=(0, 0, 0), font=font)
            pages.append(img)

        pages[0].save(out_pdf_path, "PDF", resolution=150.0, save_all=True, append_images=pages[1:])

    def _office_to_pdf(self, office_path: str, out_pdf_path: str):
        """
        【Office 转 PDF】利用 win32com 无头唤醒 WPS/Office 进行格式转换。
        针对 Word、Excel、PPT 分别使用正确的底层 API。
        """
        log.info(f"[Normalize] 正在将 Office 转换为 PDF: {Path(office_path).name}")
        ext = Path(office_path).suffix.lower()
        abs_in = os.path.abspath(office_path)
        abs_out = os.path.abspath(out_pdf_path)
        app = None

        try:
            if ext in [".docx", ".doc"]:
                # 【Word 专属接口】调用 Word.Application
                app = win32com.client.Dispatch("Word.Application")
                app.Visible = False       # 隐藏窗口
                app.DisplayAlerts = False # 禁止弹窗
                _disable_macros(app)      # 禁止文档宏
                doc = app.Documents.Open(abs_in)
                doc.SaveAs(abs_out, FileFormat=17) # 17 是 Word 专属的 PDF 格式常量
                doc.Close(False)

            elif ext in [".xlsx", ".xls"]:
                # 【Excel 专属接口】调用 Excel.Application
                app = win32com.client.Dispatch("Excel.Application")
                app.Visible = False
                app.DisplayAlerts = False
                _disable_macros(app)
                wb = app.Workbooks.Open(abs_in)
                
                # 【排版优化】自动将所有列缩放到一页宽，防止打印出来被切断
                # 加入 try-except 防止因电脑没有默认打印机导致 PageSetup 报错崩溃
                try:
                    sheet = wb.ActiveSheet
                    sheet.PageSetup.Zoom = False
                    sheet.PageSetup.FitToPagesWide = 1
                    sheet.PageSetup.FitToPagesTall = False
                except Exception as setup_err:
                    log.warning(f"[Normalize] Excel 排版自动缩放设置失败，将按默认排版输出: {setup_err}")
                
                wb.ExportAsFixedFormat(0, abs_out) # 0 是 Excel 专属的 PDF 格式常量
                wb.Close(False)

            elif ext in [".pptx", ".ppt"]:
                # 【PPT 专属接口】调用 PowerPoint.Application
                app = win32com.client.Dispatch("PowerPoint.Application")
                _disable_macros(app)
                # 坑点：PPT 不允许 Visible=False，必须用 WithWindow=False
                pres = app.Presentations.Open(abs_in, WithWindow=False)
                pres.SaveAs(abs_out, 32) # 32 是 PPT 专属的 PDF 格式常量
                pres.Close()

            else:
                raise ValueError(f"不支持的 Office 格式: {ext}")

            log.info(f"[Normalize] Office 转 PDF 成功")
        except Exception as e:
            log.error(f"[Normalize] Office 转换失败: {e}")
            raise RuntimeError(f"Office 转换失败 ({ext}): {e}")
        finally:
            # 【极其重要】必须确保后台进程被彻底杀掉，防止产生幽灵进程占用文件或内存
            if app is not None:
                try:
                    app.Quit()
                except Exception:
                    pass

    def _normalize(self, file_path: str) -> str:
        """【统一路由】将所有支持的文件，变成临时目录里的一个 PDF 文件。"""
        ext = Path(file_path).suffix.lower()
        
        # 使用 uuid 生成随机临时文件名，防止多线程在同一秒处理时产生覆盖冲突
        temp_pdf_path = str(self.temp_dir / f"temp_{uuid.uuid4().hex[:8]}.pdf")

        if ext in IMAGE_SUFFIXES:
            self._img_to_pdf(file_path, temp_pdf_path)
        elif ext in TEXT_SUFFIXES:
            self._text_to_pdf(file_path, temp_pdf_path)
        elif ext in OFFICE_SUFFIXES:
            self._office_to_pdf(file_path, temp_pdf_path)
        elif ext == ".pdf":
            # PDF 本身就是最终格式，直接复制透传
            shutil.copy2(file_path, temp_pdf_path)
        else:
            raise ValueError(f"不支持的未知格式: {ext}")

        return temp_pdf_path

    # ==========================================
    # 第三层：双轨执行与降级兜底
    # ==========================================
    def _fallback_to_desktop(self, temp_pdf: str, is_fallback: bool = False) -> str:
        """【模式 A】将 PDF 复制到桌面保存，文件名带微秒时间戳防同秒覆盖。"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        desktop_pdf = str(self.desktop_path / f"print_{timestamp}.pdf")
        shutil.copy2(temp_pdf, desktop_pdf)
        
        if is_fallback:
            log.warning(f"[Fallback] ⚠️ 真实打印失败，已触发降级保存至桌面: {desktop_pdf}")
        else:
            log.info(f"[Mode A] ✅ 无实体打印机，已降级保存至桌面: {desktop_pdf}")
        return desktop_pdf

    def execute(
        self, file_path: str, intent=None, prepared_pdf: str | None = None,
        printer: str | None = None,
    ) -> ProcessResult:
        """【核心主入口】加互斥锁，串行化 Office COM 转换与真实打印。

        :param prepared_pdf: prepare_pdf() 预转换得到的临时 PDF 路径；传入时跳过重复转换并直接复用，
                             执行结束后由引擎负责清理该临时文件。
        :param printer: 本次任务的指定打印机（优先于设置指定与系统默认；None 表示自动）。
        """
        with self._lock:
            return self._execute_unlocked(file_path, intent, prepared_pdf, printer=printer)

    def prepare_pdf(self, file_path: str) -> str:
        """【预转换】把文件统一转为临时 PDF 并返回路径，供报价/预览/打印复用。"""
        log.info(f"[Prepare] 预处理文件: {Path(file_path).name}")
        pythoncom.CoInitialize()
        try:
            with self._lock:
                return self._normalize(file_path)
        finally:
            pythoncom.CoUninitialize()

    def _execute_unlocked(
        self, file_path: str, intent=None, prepared_pdf: str | None = None,
        printer: str | None = None,
    ) -> ProcessResult:
        """
        【核心执行体】由 execute 在持锁状态下调用。
        :param file_path: 待打印/处理的文件路径
        :param intent: 解析出的打印意图对象 (包含 copies, color, sides)
        :param prepared_pdf: 已预转换的临时 PDF（可选）
        :return: ProcessResult 统一结果模型
        """
        log.info(f"========== 开始处理: {Path(file_path).name} ==========")
        temp_pdf = prepared_pdf

        # 【核心修复】无论调用方（GUI还是后台）是否初始化了 COM，引擎内部先自我兜底
        # 否则在子线程中调用 Office 必定报 (-2147221008, '尚未调用 CoInitialize。')
        pythoncom.CoInitialize()

        try:
            # 1. 格式归一化（万物皆可转 PDF）；调用方已预转换时直接复用
            if temp_pdf is None:
                temp_pdf = self._normalize(file_path)

            # 2. 探测实体机（本次指定 > 设置指定 > 系统默认 > 枚举）
            physical_printer = self._probe_physical_printer(printer) if printer else self._probe_physical_printer()

            # 3. 策略分轨：如果没有实体机，或者没装 SumatraPDF，直接走模式 A (降级存桌面)
            if not physical_printer or not self.sumatra_path:
                if physical_printer and not self.sumatra_path:
                    log.warning(f"[Engine] 发现实体机，但未安装 SumatraPDF，无法静默打印，降级到模式 A。")
                
                final_path = self._fallback_to_desktop(temp_pdf, is_fallback=False)
                return ProcessResult(
                    status="saved", mode="A", output_path=final_path,
                    message="已保存到桌面（未连接实体打印机或缺少 SumatraPDF）",
                )

            # 4. 进入模式 B（真实静默打印）
            try:
                log.info(f"[Mode B] 正在发送 PDF 到实体打印机 ({physical_printer})...")
                
                # 提取原始参数
                copies = intent.copies if intent else 1
                color_arg = "color" if intent and intent.color == "color" else "monochrome"
                sides_arg = "duplex" if intent and intent.sides == "double" else "simplex"
                
                # 【阶梯降级策略】构建从最理想 -> 到最基础的尝试列表
                attempts = []
                if color_arg == "color" and sides_arg == "duplex":
                    attempts = [
                        f"{copies}x,color,duplex",      # 阶梯 1：彩印 + 双面
                        f"{copies}x,monochrome,duplex", # 阶梯 2：黑白 + 双面
                        f"{copies}x,monochrome,simplex" # 阶梯 3：黑白 + 单面
                    ]
                elif color_arg == "color" and sides_arg == "simplex":
                    attempts = [
                        f"{copies}x,color,simplex",     # 阶梯 1：彩印 + 单面
                        f"{copies}x,monochrome,simplex" # 阶梯 2：黑白 + 单面
                    ]
                elif color_arg == "monochrome" and sides_arg == "duplex":
                    attempts = [
                        f"{copies}x,monochrome,duplex", # 阶梯 1：黑白 + 双面
                        f"{copies}x,monochrome,simplex" # 阶梯 2：黑白 + 单面
                    ]
                else:
                    attempts = [f"{copies}x,monochrome,simplex"]

                last_error = None
                
                # 遍历阶梯尝试打印
                for i, print_settings in enumerate(attempts):
                    try:
                        if i > 0:
                            log.warning(f"[Mode B Fallback] 尝试降级打印配置: {print_settings}")
                            
                        cmd = [
                            self.sumatra_path,
                            "-print-to", physical_printer,
                            "-print-settings", print_settings,  # 下发参数
                            "-silent",
                            temp_pdf
                        ]
                        
                        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                        
                        if result.returncode != 0:
                            raise RuntimeError(f"错误码 {result.returncode}: {result.stderr}")
                        
                        # 如果成功了
                        job_count = query_printer_jobs(physical_printer)
                        if job_count is not None:
                            log.info(f"[Mode B] 打印机队列当前作业数: {job_count}")
                        if i == 0:
                            log.info(f"[Mode B] ✅ 按原需求成功出纸！")
                            return ProcessResult(status="success", mode="B", message="已发送至打印机出纸")
                        else:
                            log.warning(f"[Mode B Fallback] ⚠️ 硬件不支持原需求，已自动降级为 [{print_settings}] 出纸。")
                            return ProcessResult(
                                status="fallback", mode="B->B",
                                message=f"硬件能力受限，已降级为 {print_settings} 打印",
                            )
                            
                    except Exception as e:
                        last_error = e
                        log.warning(f"[Mode B Error] 配置 [{print_settings}] 打印失败: {e}")
                        # 继续循环，尝试下一个更低的阶梯

                # 如果所有阶梯都失败了，抛出最后的异常进入终极兜底
                raise RuntimeError(f"所有阶梯降级尝试均失败，最后错误: {last_error}")

            except Exception as final_error:
                # 【终极兜底】打印彻底失败，存桌面保底
                log.error(f"[Mode B Error] 打印彻底失败: {final_error}")
                final_path = self._fallback_to_desktop(temp_pdf, is_fallback=True)
                return ProcessResult(
                    status="fallback", mode="B->A", output_path=final_path,
                    message="打印机严重异常，已降级保存到桌面",
                )

        except Exception as e:
            log.error(f"[Error] 处理严重失败: {e}")
            return ProcessResult(status="failed", message=str(e))
            
        finally:
            # 5. 无论成功、失败还是降级，最后必须清理掉临时文件
            if temp_pdf and os.path.exists(temp_pdf):
                try:
                    os.remove(temp_pdf)
                    log.info(f"[Cleanup] 临时文件已清理")
                except OSError:
                    pass
            
            # 【核心修复】引擎退出前必须反初始化 COM 组件，释放资源防止内存泄漏
            pythoncom.CoUninitialize()