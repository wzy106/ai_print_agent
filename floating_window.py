import sys
import re
import time
import tempfile
import logging
import threading
import pythoncom
from collections import deque
from pathlib import Path
from PyQt5.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QListWidget,
    QPushButton, QMenu, QAction, QSystemTrayIcon, QGraphicsDropShadowEffect, QMessageBox,
    QDialog, QFormLayout, QLineEdit, QComboBox, QFileDialog, QDialogButtonBox,
    QListWidgetItem, QSpinBox, QDoubleSpinBox, QCheckBox, QInputDialog,
)
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QPixmap
from logging.handlers import RotatingFileHandler
from datetime import datetime

# ==========================================
# 依赖导入与全局配置
# ==========================================
from settings import (
    DEFAULT_LOG_DIR, PRICE_KEYS, PRICE_PER_SHEET, default_config, load_user_settings,
    save_user_settings,
)
from watch_print import PrintLogDB, fetch_ollama_models, model_installed
from pipeline import ConfirmDecision, process_file, reprint_order
from quote import calc_quote
from orders import (
    OrderDB, ORDER_CANCELLED, ORDER_FAILED, ORDER_PENDING,
    ORDER_PICKED, ORDER_PRINTED, ORDER_STATUS_LABELS, export_orders_csv,
)
from print_engine import PrintEngine

# 【全局单例】整个应用生命周期只实例化一次打印引擎，避免每次处理文件时重复探测环境、读注册表。
global_print_engine = PrintEngine()

# 全局配置：与后台监控共用 settings.default_config()，默认值只维护一处
config = default_config()

log = logging.getLogger("floating_window")

# 意图关键词正则：用于过滤剪贴板里的垃圾信息，只有包含这些词才认为是“打印需求”
INTENT_KEYWORDS = re.compile(r"(打印|彩|黑白|单面|双面|\d+份|[一二两三四五六七八九十]+份)")

# 时间窗口（秒）：如果剪贴板变动超过这个时间，就认为是历史脏数据，不再与拖拽的文件绑定
CLIPBOARD_TIMEOUT = 15.0

# 悬浮窗尺寸与边缘拖拽缩放
WINDOW_DEFAULT_WIDTH = 340
WINDOW_DEFAULT_HEIGHT = 480
WINDOW_MIN_WIDTH = 300
WINDOW_MIN_HEIGHT = 380
WINDOW_SHADOW_MARGIN = 10  # main_widget 四周给阴影预留的透明边距
WINDOW_RESIZE_MARGIN = 12  # 鼠标靠近面板边缘多少像素内可拖拽缩放

# 剪贴板需求截图的临时保存目录
CLIPBOARD_IMAGE_DIR = Path(tempfile.gettempdir()) / "AI_Print_Shop"


def _save_clipboard_image(image) -> str | None:
    """把剪贴板里的截图保存为临时 PNG，返回路径；同时顺带清理一天前的旧截图。"""
    try:
        CLIPBOARD_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for old in CLIPBOARD_IMAGE_DIR.glob("clip_*.png"):
            try:
                if now - old.stat().st_mtime > 86400:
                    old.unlink()
            except OSError:
                pass
        path = CLIPBOARD_IMAGE_DIR / f"clip_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
        if not image.save(str(path), "PNG"):
            return None
        return str(path)
    except Exception:
        log.exception("保存剪贴板截图失败")
        return None


# ==========================================
# 核心类 1：后台工作线程 (防止 UI 卡死)
# ==========================================
class ParseWorker(QThread):
    """
    【作用】后台异步处理任务。
    【为什么用 QThread】解析图片、调用大模型、打印文件等操作极其耗时。
    如果在主线程直接跑，整个悬浮窗会变成“未响应”状态。必须丢给子线程处理。
    """
    # 自定义信号：参数分别为：结果字典, 提示信息, 状态码 (success/saved/fallback/ignored/cancelled/failed)
    # 【命名注意】不能命名为 finished，否则会遮蔽 QThread 内置的 finished 信号（线程真正结束的信号）
    result_ready = pyqtSignal(dict, str, str)
    # 请求主线程弹出“打印前确认”对话框（携带报价/预览字典）
    confirm_requested = pyqtSignal(dict)

    def __init__(self, file_path: str, requirement_text: str = None, requirement_image: str = None):
        super().__init__()
        self.file_path = file_path
        self.requirement_text = requirement_text
        self.requirement_image = requirement_image
        self._confirm_event = threading.Event()
        self._confirm_result = ConfirmDecision(False, "")

    def run(self):
        """线程启动后实际执行的逻辑"""
        # 【核心修复】在子线程启动时初始化 COM 组件
        # 否则 print_engine 唤醒 WPS/Office 时会报 (-2147221008, '尚未调用 CoInitialize。') 错误
        pythoncom.CoInitialize()
        
        path = Path(self.file_path)
        db = None
        try:
            if self.isInterruptionRequested():
                return
            # 独立开启数据库连接（防止多线程共享连接报错）
            db = PrintLogDB(config.db_path)
            # 委托共享 pipeline：截图/文字需求优先 → 正则/模型解析 → 报价确认 → 打印 → 落库
            confirm_callback = None if getattr(config, "auto_confirm", False) else self._request_confirm
            result = process_file(
                path, config, global_print_engine, db,
                requirement_text=self.requirement_text,
                requirement_image=self.requirement_image,
                cancel_check=self.isInterruptionRequested,
                confirm_callback=confirm_callback,
            )

            if result.status == "failed":
                self.result_ready.emit({}, result.message, "failed")
                return
            if result.status == "ignored":
                self.result_ready.emit({}, result.message, "ignored")
                return
            if result.status == "cancelled":
                self.result_ready.emit(self._to_ui_res(result, path), result.message, "cancelled")
                return

            res = self._to_ui_res(result, path)
            if result.status in ("fallback", "saved"):
                self.result_ready.emit(res, result.message, result.status)
            else:
                self.result_ready.emit(res, "完成", "success")

        except Exception as e:
            self.result_ready.emit({}, f"系统异常: {str(e)}", "failed")
        finally:
            if db: db.close()
            # 【核心修复】线程结束前必须注销 COM，释放资源，防止内存泄漏
            pythoncom.CoUninitialize()

    @staticmethod
    def _to_ui_res(result, path: Path) -> dict:
        """把 ProcessResult 转成 UI 展示用的字典。"""
        intent = result.intent
        quote = result.quote
        return {
            "file": path.name,
            "copies": intent.copies if intent else None,
            "color": intent.color if intent else None,
            "sides": intent.sides if intent else None,
            "source": result.source,
            "print_msg": result.message,
            "output_path": result.output_path,
            "order_no": result.order_no,
            "pages": quote.pages if quote else None,
            "total_price": quote.total_price if quote else None,
        }

    # ==========================================
    # 跨线程确认：工作线程发请求 → 主线程弹窗 → 结果回传
    # ==========================================
    def _request_confirm(self, quote, order_no: str) -> ConfirmDecision:
        """【工作线程侧】把报价请求发给主线程弹出确认框，并阻塞等待结果。"""
        data = {
            "order_no": order_no,
            "file": Path(self.file_path).name,
            "pages": quote.pages,
            "copies": quote.copies,
            "color": quote.color,
            "sides": quote.sides,
            "sheets": quote.sheets,
            "unit_price": quote.unit_price,
            "total_price": quote.total_price,
            "thumbnail": quote.thumbnail_path,
            "requirement": self.requirement_text or ("（截图需求，由视觉模型识别）" if self.requirement_image else ""),
            "prices": dict(getattr(config, "prices", PRICE_PER_SHEET)),
        }
        self._confirm_event.clear()
        self.confirm_requested.emit(data)
        while not self._confirm_event.wait(0.2):
            if self.isInterruptionRequested():
                return ConfirmDecision(False, "")
        return self._confirm_result

    def provide_confirm_result(
        self, confirmed: bool, customer: str = "",
        copies: int | None = None, color: str | None = None, sides: str | None = None,
        printer: str | None = None,
    ) -> None:
        """【主线程侧】确认框关闭后，把结果（含可选的参数修改与打印机）交还给等待中的工作线程。"""
        self._confirm_result = ConfirmDecision(confirmed, customer, copies, color, sides, printer)
        self._confirm_event.set()


class ReprintWorker(QThread):
    """【重打后台线程】按订单台账里保存的参数重新执行一次打印，不阻塞界面。"""
    result_ready = pyqtSignal(dict, str, str)

    def __init__(self, order_no: str):
        super().__init__()
        self.order_no = order_no

    def run(self):
        pythoncom.CoInitialize()
        db = None
        orders = None
        try:
            db = PrintLogDB(config.db_path)
            orders = OrderDB(config.db_path)
            result = reprint_order(self.order_no, config, global_print_engine, db, orders_db=orders)
            if result.status == "failed":
                self.result_ready.emit({}, result.message, "failed")
                return
            row = orders.get_order(self.order_no)
            file_name = row["file_name"] if row else self.order_no
            res = {
                "file": file_name,
                "copies": result.intent.copies if result.intent else None,
                "color": result.intent.color if result.intent else None,
                "sides": result.intent.sides if result.intent else None,
                "source": result.source,
                "print_msg": result.message,
                "output_path": result.output_path,
                "order_no": result.order_no,
                "pages": result.quote.pages if result.quote else None,
                "total_price": result.quote.total_price if result.quote else None,
            }
            if result.status in ("fallback", "saved"):
                self.result_ready.emit(res, result.message, result.status)
            else:
                self.result_ready.emit(res, "完成", "success")
        except Exception as exc:
            self.result_ready.emit({}, f"重打异常: {exc}", "failed")
        finally:
            if orders: orders.close()
            if db: db.close()
            pythoncom.CoUninitialize()


# ==========================================
# 核心类 2：启动健康检查、设置面板
# ==========================================
def _list_printers() -> list[str]:
    """枚举本机可用打印机名称（本地 + 网络），失败时返回空列表。"""
    try:
        import win32print
        flags = getattr(win32print, "PRINTER_ENUM_LOCAL", 2) | getattr(win32print, "PRINTER_ENUM_CONNECTIONS", 4)
        return [p[2] for p in win32print.EnumPrinters(flags)]
    except Exception:
        return []


class OllamaHealthWorker(QThread):
    """【启动健康检查】后台探测 Ollama 连通性与所需模型是否就绪，不阻塞 UI 启动。"""
    health_ready = pyqtSignal(bool, str)

    def run(self):
        names = fetch_ollama_models(config.ollama_host)
        if names is None:
            self.health_ready.emit(False, "未连接 Ollama：非文件名/剪贴板关键词需求将无法解析")
            return
        missing = []
        if not model_installed(config.ollama_model, names):
            missing.append(config.ollama_model)
        if not model_installed(config.ollama_vision_model, names):
            missing.append(config.ollama_vision_model)
        if missing:
            self.health_ready.emit(False, f"缺少模型：{', '.join(missing)}（请执行 ollama pull）")
        else:
            self.health_ready.emit(True, f"Ollama 就绪：{config.ollama_model} / {config.ollama_vision_model}")


class SettingsDialog(QDialog):
    """【设置面板】监控目录、打印机、报价表、Ollama 模型与自动确认策略，保存到 settings.json 并即时生效。"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("打印管家设置")
        self.resize(470, 660)
        form = QFormLayout(self)

        self.dir_edit = QLineEdit(str(config.watch_dir))
        browse_btn = QPushButton("浏览...")
        browse_btn.clicked.connect(self._browse_dir)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self.dir_edit)
        dir_row.addWidget(browse_btn)
        form.addRow("监控目录", dir_row)

        self.printer_combo = QComboBox()
        self.printer_combo.addItem("自动（优先系统默认打印机）", "")
        for name in _list_printers():
            self.printer_combo.addItem(name, name)
        if config.printer_name and self.printer_combo.findData(config.printer_name) < 0:
            self.printer_combo.addItem(config.printer_name, config.printer_name)
        index = self.printer_combo.findData(config.printer_name or "")
        if index >= 0:
            self.printer_combo.setCurrentIndex(index)
        form.addRow("指定打印机", self.printer_combo)

        self.ollama_host_edit = QLineEdit(config.ollama_host)
        form.addRow("Ollama 地址", self.ollama_host_edit)
        self.ollama_model_edit = QLineEdit(config.ollama_model)
        form.addRow("文本模型", self.ollama_model_edit)
        self.ollama_vision_edit = QLineEdit(config.ollama_vision_model)
        form.addRow("视觉模型", self.ollama_vision_edit)
        self.ollama_timeout_spin = QDoubleSpinBox()
        self.ollama_timeout_spin.setRange(1.0, 600.0)
        self.ollama_timeout_spin.setDecimals(1)
        self.ollama_timeout_spin.setSuffix(" 秒")
        self.ollama_timeout_spin.setValue(float(config.ollama_timeout))
        form.addRow("Ollama 超时", self.ollama_timeout_spin)
        self.ollama_retries_spin = QSpinBox()
        self.ollama_retries_spin.setRange(1, 10)
        self.ollama_retries_spin.setValue(int(config.ollama_retries))
        form.addRow("模型调用重试", self.ollama_retries_spin)
        self.stable_spin = QDoubleSpinBox()
        self.stable_spin.setRange(0.1, 10.0)
        self.stable_spin.setDecimals(1)
        self.stable_spin.setSuffix(" 秒")
        self.stable_spin.setValue(float(config.stable_seconds))
        form.addRow("文件稳定等待", self.stable_spin)

        prices = getattr(config, "prices", PRICE_PER_SHEET)
        price_labels = {
            ("mono", "single"): "黑白单面（元/张）",
            ("mono", "double"): "黑白双面（元/张）",
            ("color", "single"): "彩色单面（元/张）",
            ("color", "double"): "彩色双面（元/张）",
        }
        self.price_spins: dict[tuple[str, str], QDoubleSpinBox] = {}
        for pair, label in price_labels.items():
            spin = QDoubleSpinBox()
            spin.setDecimals(2)
            spin.setRange(0.0, 999.0)
            spin.setSingleStep(0.1)
            spin.setValue(float(prices.get(pair, PRICE_PER_SHEET[pair])))
            self.price_spins[pair] = spin
            form.addRow(label, spin)

        self.auto_confirm_check = QCheckBox("跳过确认框，拖入文件后直接打印（谨慎开启）")
        self.auto_confirm_check.setChecked(bool(getattr(config, "auto_confirm", False)))
        self.auto_confirm_check.setToolTip("开启后不再弹出缩略图/报价确认框；建议仅在完全信任文件名与复制需求时使用。")
        form.addRow("自动确认", self.auto_confirm_check)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _browse_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择监控目录", self.dir_edit.text())
        if path:
            self.dir_edit.setText(path)

    def _save(self):
        global config
        auto_confirm = self.auto_confirm_check.isChecked()
        if auto_confirm and not getattr(config, "auto_confirm", False):
            reply = QMessageBox.question(
                self, "确认开启自动打印",
                "开启后，拖入文件并识别到需求时会跳过确认框直接出纸。\n确定要开启吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        data = load_user_settings()
        data["watch_dir"] = self.dir_edit.text().strip()
        data["printer_name"] = self.printer_combo.currentData() or ""
        data["ollama_host"] = self.ollama_host_edit.text().strip().rstrip("/")
        data["ollama_model"] = self.ollama_model_edit.text().strip()
        data["ollama_vision_model"] = self.ollama_vision_edit.text().strip()
        data["ollama_timeout"] = round(self.ollama_timeout_spin.value(), 2)
        data["ollama_retries"] = int(self.ollama_retries_spin.value())
        data["stable_seconds"] = round(self.stable_spin.value(), 2)
        data["auto_confirm"] = auto_confirm
        data["prices"] = {
            PRICE_KEYS[pair]: round(spin.value(), 4) for pair, spin in self.price_spins.items()
        }
        try:
            save_user_settings(data)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", f"无法写入设置文件：{exc}")
            return

        # 重新加载全局配置并即时生效
        config = default_config()
        global_print_engine.set_preferred_printer(config.printer_name)
        self.accept()


# ==========================================
# 核心类 3：打印前确认与订单台账
# ==========================================
class ConfirmPrintDialog(QDialog):
    """【打印前确认】展示订单号、页数、价格与首页缩略图；份数/颜色/单双面可现场修改并实时重算。"""
    def __init__(self, data: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("打印前确认")
        self.resize(420, 590)
        self.customer_name = ""
        self._pages = int(data.get("pages") or 1)
        self._prices = data.get("prices") or PRICE_PER_SHEET
        self.copies = int(data.get("copies") or 1)
        self.color = data.get("color") if data.get("color") in ("mono", "color") else "mono"
        self.sides = data.get("sides") if data.get("sides") in ("single", "double") else "single"
        self.printer: str | None = None
        layout = QVBoxLayout(self)

        title = QLabel(f"订单 {data.get('order_no', '')} · {data.get('file', '')}")
        title.setStyleSheet("font-weight: bold; font-size: 14px;")
        title.setWordWrap(True)
        layout.addWidget(title)

        thumb = QLabel()
        thumb.setAlignment(Qt.AlignCenter)
        thumb_path = data.get("thumbnail")
        pixmap = QPixmap(thumb_path) if thumb_path else QPixmap()
        if not pixmap.isNull():
            thumb.setPixmap(pixmap.scaled(220, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            thumb.setText("📄 暂无预览图")
            thumb.setStyleSheet("color: #888; font-size: 13px; padding: 20px;")
        layout.addWidget(thumb)

        # 可编辑的打印参数：份数 / 颜色 / 单双面
        params = QHBoxLayout()
        params.addWidget(QLabel("份数："))
        self.copies_spin = QSpinBox()
        self.copies_spin.setRange(1, 100)
        self.copies_spin.setValue(self.copies)
        self.copies_spin.valueChanged.connect(self._recalc)
        params.addWidget(self.copies_spin)
        params.addWidget(QLabel("颜色："))
        self.color_combo = QComboBox()
        self.color_combo.addItem("黑白", "mono")
        self.color_combo.addItem("彩色", "color")
        self.color_combo.setCurrentIndex(max(0, self.color_combo.findData(self.color)))
        self.color_combo.currentIndexChanged.connect(self._recalc)
        params.addWidget(self.color_combo)
        params.addWidget(QLabel("单双面："))
        self.sides_combo = QComboBox()
        self.sides_combo.addItem("单面", "single")
        self.sides_combo.addItem("双面", "double")
        self.sides_combo.setCurrentIndex(max(0, self.sides_combo.findData(self.sides)))
        self.sides_combo.currentIndexChanged.connect(self._recalc)
        params.addWidget(self.sides_combo)
        layout.addLayout(params)

        # 本次任务的打印机选择：自动（跟随设置指定/系统默认）或现场手动指定
        printer_row = QHBoxLayout()
        printer_row.addWidget(QLabel("本次打印机："))
        self.printer_combo = QComboBox()
        self.printer_combo.addItem("自动（设置指定/系统默认）", "")
        printers = data.get("printers")
        if printers is None:
            printers = _list_printers()
        for name in printers:
            self.printer_combo.addItem(name, name)
        if config.printer_name and self.printer_combo.findData(config.printer_name) < 0:
            self.printer_combo.addItem(config.printer_name, config.printer_name)
        printer_row.addWidget(self.printer_combo, 1)
        self.printer_combo.currentIndexChanged.connect(self._recalc)
        layout.addLayout(printer_row)

        self.info_label = QLabel()
        self.info_label.setStyleSheet("font-size: 13px; padding: 6px 0;")
        layout.addWidget(self.info_label)

        requirement = data.get("requirement")
        if requirement:
            req_label = QLabel(f"需求原文：{requirement}")
            req_label.setWordWrap(True)
            req_label.setStyleSheet("color: #555; font-size: 12px;")
            layout.addWidget(req_label)

        self.customer_edit = QLineEdit()
        self.customer_edit.setPlaceholderText("客户微信昵称/备注（可选）")
        layout.addWidget(self.customer_edit)

        buttons = QDialogButtonBox()
        ok_btn = buttons.addButton("✅ 确认打印", QDialogButtonBox.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.RejectRole)
        ok_btn.setDefault(True)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._recalc()

    def _recalc(self, *_args):
        """参数修改后实时重算用纸张数、单价与总价。"""
        self.copies = self.copies_spin.value()
        self.color = self.color_combo.currentData() or "mono"
        self.sides = self.sides_combo.currentData() or "single"
        self.printer = self.printer_combo.currentData() or None
        quote = calc_quote(self._pages, self.copies, self.color, self.sides, prices=self._prices)
        color_text = "彩色" if quote.color == "color" else "黑白"
        sides_text = "双面" if quote.sides == "double" else "单面"
        self.info_label.setText(
            f"页数：{quote.pages} 页    份数：{quote.copies} 份\n"
            f"颜色：{color_text}    单双面：{sides_text}\n"
            f"用纸：每份约 {quote.sheets} 张    单价：¥{quote.unit_price:.2f}/张\n"
            f"预计金额：¥{quote.total_price:.2f}"
        )

    def _on_accept(self):
        self.customer_name = self.customer_edit.text().strip()
        self.printer = self.printer_combo.currentData() or None
        self.accept()


class OrdersDialog(QDialog):
    """【订单台账】查看/搜索订单、按状态筛选、标记已取件/收款、改价、取消、重打并导出 CSV。"""
    reprint_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("订单台账")
        self.resize(760, 560)
        self.orders_db = OrderDB(config.db_path)
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("筛选："))
        self.filter_combo = QComboBox()
        self.filter_combo.addItem("全部", None)
        self.filter_combo.addItem("已打印待取", ORDER_PRINTED)
        self.filter_combo.addItem("已取件", ORDER_PICKED)
        self.filter_combo.addItem("待确认", ORDER_PENDING)
        self.filter_combo.addItem("已取消", ORDER_CANCELLED)
        self.filter_combo.addItem("打印失败", ORDER_FAILED)
        self.filter_combo.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.filter_combo)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索订单号/客户/文件名")
        self.search_edit.textChanged.connect(self.refresh)
        top.addWidget(self.search_edit)
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.refresh)
        top.addWidget(refresh_btn)
        layout.addLayout(top)

        self.summary_label = QLabel("")
        layout.addWidget(self.summary_label)

        self.order_list = QListWidget()
        self.order_list.setWordWrap(True)
        layout.addWidget(self.order_list)

        action_row = QHBoxLayout()
        picked_btn = QPushButton("标记已取件")
        picked_btn.clicked.connect(self.mark_picked)
        paid_btn = QPushButton("标记已收款")
        paid_btn.clicked.connect(self.mark_paid)
        price_btn = QPushButton("修改价格")
        price_btn.clicked.connect(self.update_price)
        cancel_btn = QPushButton("取消订单")
        cancel_btn.clicked.connect(self.cancel_order)
        action_row.addWidget(picked_btn)
        action_row.addWidget(paid_btn)
        action_row.addWidget(price_btn)
        action_row.addWidget(cancel_btn)
        action_row.addStretch()
        layout.addLayout(action_row)

        bottom = QHBoxLayout()
        reprint_btn = QPushButton("重打此单")
        reprint_btn.clicked.connect(self.request_reprint)
        export_btn = QPushButton("导出 CSV")
        export_btn.clicked.connect(self.export_csv)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(reprint_btn)
        bottom.addWidget(export_btn)
        bottom.addStretch()
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        self.refresh()

    def _current_filter(self) -> tuple[str, str | None]:
        return self.search_edit.text().strip(), self.filter_combo.currentData()

    def refresh(self, *_args):
        self.order_list.clear()
        keyword, status = self._current_filter()
        rows = self.orders_db.search_orders(keyword=keyword, status=status, limit=200)
        for row in rows:
            label = ORDER_STATUS_LABELS.get(row["status"], row["status"])
            customer = row["customer"] or "-"
            color_text = "彩色" if row["color"] == "color" else "黑白"
            sides_text = "双面" if row["sides"] == "double" else "单面"
            created = str(row["created_at"])[:19].replace("T", " ")
            paid_text = "已收款" if row["paid"] else "未收款"
            text = (
                f"{row['order_no']}  [{label}]  [{paid_text}]  客户: {customer}\n"
                f"   {row['file_name']} | {row['pages']}页×{row['copies']}份 | {color_text}{sides_text}"
                f" | ¥{row['total_price']:.2f} | {created}"
            )
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, row["order_no"])
            item.setData(Qt.UserRole + 1, row["status"])
            item.setData(Qt.UserRole + 2, bool(row["paid"]))
            item.setData(Qt.UserRole + 3, float(row["total_price"]))
            self.order_list.addItem(item)
        summary = self.orders_db.summarize(keyword=keyword, status=status)
        pending_rows = self.orders_db.search_orders(status=ORDER_PRINTED, limit=500)
        self.summary_label.setText(
            f"当前显示 {len(rows)} 单（共 {summary['total']} 单）；已打印待取 {len(pending_rows)} 单；"
            f"已收 ¥{summary['paid_amount']:.2f} | 待收 ¥{summary['unpaid_amount']:.2f}"
        )

    def mark_picked(self):
        item = self.order_list.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条订单")
            return
        order_no = item.data(Qt.UserRole)
        status = item.data(Qt.UserRole + 1)
        if status != ORDER_PRINTED:
            QMessageBox.information(self, "提示", "只有“已打印待取”的订单才能标记为已取件")
            return
        self.orders_db.set_status(order_no, ORDER_PICKED)
        self.refresh()

    def mark_paid(self):
        item = self.order_list.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条订单")
            return
        order_no = item.data(Qt.UserRole)
        status = item.data(Qt.UserRole + 1)
        if item.data(Qt.UserRole + 2):
            QMessageBox.information(self, "提示", "该订单已标记为已收款")
            return
        if status not in (ORDER_PRINTED, ORDER_PICKED):
            QMessageBox.information(self, "提示", "只有已打印/已取件的订单才能标记收款")
            return
        self.orders_db.set_paid(order_no, True)
        self.refresh()

    def update_price(self):
        item = self.order_list.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条订单")
            return
        order_no = item.data(Qt.UserRole)
        current = float(item.data(Qt.UserRole + 3) or 0.0)
        value, ok = QInputDialog.getDouble(
            self, "修改订单价格", f"订单 {order_no} 的新总价（元）：", current, 0.0, 99999.0, 2,
        )
        if not ok:
            return
        self.orders_db.update_total_price(order_no, value)
        self.refresh()

    def cancel_order(self):
        item = self.order_list.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条订单")
            return
        order_no = item.data(Qt.UserRole)
        status = item.data(Qt.UserRole + 1)
        if status == ORDER_CANCELLED:
            QMessageBox.information(self, "提示", "该订单已经取消")
            return
        reply = QMessageBox.question(
            self, "取消订单", f"确定取消订单 {order_no} 吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self.orders_db.set_status(order_no, ORDER_CANCELLED)
        self.refresh()

    def request_reprint(self):
        item = self.order_list.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条订单")
            return
        order_no = item.data(Qt.UserRole)
        reply = QMessageBox.question(
            self, "重打订单",
            f"确定按订单 {order_no} 保存的文件与份数/颜色/单双面重新打印吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self.reprint_requested.emit(order_no)

    def export_csv(self):
        keyword, status = self._current_filter()
        rows = self.orders_db.search_orders(keyword=keyword, status=status, limit=100000)
        if not rows:
            QMessageBox.information(self, "提示", "当前筛选条件下没有可导出的订单")
            return
        default_name = f"orders_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        path, _ = QFileDialog.getSaveFileName(self, "导出订单", default_name, "CSV 文件 (*.csv)")
        if not path:
            return
        try:
            count = export_orders_csv(rows, path)
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", f"无法写入文件：{exc}")
            return
        QMessageBox.information(self, "导出成功", f"已导出 {count} 条订单到：\n{path}")


# ==========================================
# 核心类 4：悬浮窗主界面
# ==========================================
class FloatingWindow(QWidget):
    """
    【作用】构建整个桌面悬浮挂件的 UI，并处理拖拽、剪贴板监听等交互。
    """
    def __init__(self):
        super().__init__()
        # 待绑定需求文字的拖入文件队列（支持一次拖入多个文件）
        self.pending_files: list[str] = []
        self.is_quitting = False

        # 维护一个 worker 集合，防止快速拖拽时旧线程被垃圾回收(GC)导致崩溃
        self._workers = set()

        # 打印前确认框排队：多个文件同时就绪时依次弹出，避免模态框叠罗汉
        self._confirm_queue: deque = deque()
        self._confirm_active = False

        # 【核心属性】记录最后一次剪贴板发生变动的时间戳
        self.last_clipboard_time = 0.0
        self.last_clipboard_image_path: str | None = None
        self.last_clipboard_image_time = 0.0

        self.initUI()
        self.init_clipboard()
        self.init_tray()
        self._start_health_check()

    def _start_health_check(self):
        """【启动探测】后台检查 Ollama 与模型状态，结果写入任务列表，不阻塞界面。"""
        self.health_worker = OllamaHealthWorker(self)
        self.health_worker.health_ready.connect(self.on_health_ready)
        self.health_worker.start()

    def on_health_ready(self, ok: bool, msg: str):
        icon = "🔌" if ok else "⚠️"
        self.task_list.addItem(f"{icon} {msg}")
        logger = logging.getLogger("floating_window")
        if ok:
            logger.info(msg)
        else:
            logger.warning(msg)

    def initUI(self):
        """【UI 初始化】搭建窗口骨架、样式表与各个控件"""
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        # 恢复上次关闭时的窗口大小（非法/越界尺寸回退默认值）
        width, height = WINDOW_DEFAULT_WIDTH, WINDOW_DEFAULT_HEIGHT
        saved_size = load_user_settings().get("window_size")
        if isinstance(saved_size, (list, tuple)) and len(saved_size) == 2:
            try:
                saved_w, saved_h = int(saved_size[0]), int(saved_size[1])
                if saved_w >= WINDOW_MIN_WIDTH and saved_h >= WINDOW_MIN_HEIGHT:
                    width, height = min(saved_w, 2400), min(saved_h, 2400)
            except (TypeError, ValueError):
                pass
        self.resize(width, height)
        self.setMinimumSize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)
        self.setFocusPolicy(Qt.StrongFocus)

        self.main_widget = QWidget(self)
        self.main_widget.setGeometry(
            WINDOW_SHADOW_MARGIN, WINDOW_SHADOW_MARGIN,
            max(0, width - WINDOW_SHADOW_MARGIN * 2), max(0, height - WINDOW_SHADOW_MARGIN * 2),
        )
        self.main_widget.setMouseTracking(True)
        self.setMouseTracking(True)
        self.main_widget.setStyleSheet("QWidget { background-color: rgba(25, 25, 30, 240); border-radius: 15px; }")
        
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setColor(QColor(0, 0, 0, 150))
        shadow.setOffset(0, 0)
        self.main_widget.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self.main_widget)
        layout.setContentsMargins(15, 15, 15, 15)

        # 顶部状态栏
        top_layout = QHBoxLayout()
        self.status_label = QLabel("🟢 等待文件")
        self.status_label.setStyleSheet("color: #00ff00; font-weight: bold; font-size: 14px;")
        
        self.close_btn = QPushButton("✖")
        self.close_btn.setFixedSize(24, 24)
        self.close_btn.setStyleSheet("QPushButton { color: #888; font-weight: bold; border: none; } QPushButton:hover { color: white; }")
        self.close_btn.clicked.connect(self.hide) 
        
        top_layout.addWidget(self.status_label)
        top_layout.addStretch()
        top_layout.addWidget(self.close_btn)
        layout.addLayout(top_layout)

        # 拖拽接收区
        self.drop_area = QLabel("📥 请将文件拖拽至此\n然后去微信复制需求文字")
        self.drop_area.setAlignment(Qt.AlignCenter)
        self.reset_drop_area()
        layout.addWidget(self.drop_area)

        # 手动兜底读取按钮
        self.manual_btn = QPushButton("📋 手动读取需求（文字/截图）")
        self.manual_btn.setStyleSheet("""
            QPushButton { background-color: #333; color: white; border-radius: 5px; padding: 5px; font-size: 12px; }
            QPushButton:hover { background-color: #444; }
        """)
        self.manual_btn.clicked.connect(self.manual_read_clipboard)
        layout.addWidget(self.manual_btn)

        # 设置面板入口（监控目录 / 指定打印机）
        self.settings_btn = QPushButton("⚙️ 设置")
        self.settings_btn.setStyleSheet(self.manual_btn.styleSheet())
        self.settings_btn.clicked.connect(self.open_settings)
        layout.addWidget(self.settings_btn)

        # 订单台账入口
        self.orders_btn = QPushButton("📋 订单台账")
        self.orders_btn.setStyleSheet(self.manual_btn.styleSheet())
        self.orders_btn.clicked.connect(self.open_orders)
        layout.addWidget(self.orders_btn)

        # 历史任务列表
        self.task_list = QListWidget()
        self.task_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.task_list.setWordWrap(True)
        self.task_list.setStyleSheet("""
            QListWidget { background-color: transparent; border: none; color: #ddd; font-family: Consolas; font-size: 12px; }
            QListWidget::item { border-bottom: 1px solid #333; padding: 8px 0px; }
            QScrollBar:vertical { background: transparent; width: 6px; }
            QScrollBar::handle:vertical { background: rgba(255,255,255,50); min-height: 20px; border-radius: 3px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        """)
        layout.addWidget(self.task_list)

        self.setAcceptDrops(True)
        self.drag_position = None
        # 鼠标缩放状态：当前拖动的边(左/右/上/下)、按下时的全局坐标与窗口几何
        self._resize_edges: tuple[bool, bool, bool, bool] | None = None
        self._resize_start_global = None
        self._resize_start_geom = None

    def open_settings(self):
        """打开设置对话框（监控目录 / 指定打印机）。"""
        SettingsDialog(self).exec_()

    def open_orders(self):
        """打开订单台账对话框（筛选/搜索/改价/取消/重打/收款/导出）。"""
        dialog = OrdersDialog(self)
        dialog.reprint_requested.connect(self.start_reprint)
        dialog.exec_()
        dialog.orders_db.close()

    def start_reprint(self, order_no: str):
        """从订单台账发起重打任务（后台线程执行，不阻塞台账窗口）。"""
        worker = ReprintWorker(order_no)
        worker.result_ready.connect(self.on_parse_finished)
        worker.finished.connect(self._on_worker_finished)
        self._workers.add(worker)
        self.update_status(f"⚙️ 正在重打订单 {order_no}...", "#ffaa00")
        worker.start()

    def init_clipboard(self):
        """【初始化剪贴板监听】一旦系统剪贴板发生改变，立刻触发"""
        self.clipboard = QApplication.clipboard()
        self.clipboard.dataChanged.connect(self.on_clipboard_changed)

    def init_tray(self):
        """【初始化系统托盘】在右下角任务栏生成图标（优先使用 assets/app.ico）"""
        icon_path = Path(__file__).resolve().parent / "assets" / "app.ico"
        if icon_path.exists():
            app_icon = QIcon(str(icon_path))
            self.setWindowIcon(app_icon)
        else:
            app_icon = self.style().standardIcon(self.style().SP_ComputerIcon)
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(app_icon)
        self.tray_icon.setToolTip("AI 打印管家")
        
        tray_menu = QMenu()
        show_action = QAction("显示面板", self)
        show_action.triggered.connect(self.showNormal)
        quit_action = QAction("彻底退出", self)
        quit_action.triggered.connect(self.safe_quit)
        
        tray_menu.addAction(show_action)
        tray_menu.addAction(quit_action)
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.show()

    def safe_quit(self):
        """【安全退出】遍历正在跑的任务，弹窗警告"""
        self.is_quitting = True
        
        # 检查集合中是否还有存活的线程
        running_workers = [w for w in self._workers if w.isRunning()]
        if running_workers:
            reply = QMessageBox.warning(
                self, "正在处理", "有任务正在识别或打印中。\n强行退出可能导致任务中断！\n确定退出吗？", 
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply == QMessageBox.No: 
                self.is_quitting = False
                return
            
            # 协作式退出：设置中断标志并等待线程自行收尾（不调用 terminate，避免数据库/临时文件损坏）
            for w in running_workers:
                w.requestInterruption()
            deadline = time.time() + 5.0
            for w in running_workers:
                remaining_ms = max(0, int((deadline - time.time()) * 1000))
                w.wait(remaining_ms)
        
        self.tray_icon.hide()
        QApplication.quit()

    # ==========================================
    # 核心事件监听（剪贴板与拖拽）
    # ==========================================
    def on_clipboard_changed(self):
        """【自动监听】剪贴板变化触发：文字需求按关键词绑定；截图需求交给视觉模型识别。"""
        mime = self.clipboard.mimeData()
        if mime is not None and mime.hasImage():
            image = self.clipboard.image()
            if not image.isNull():
                saved = _save_clipboard_image(image)
                if saved:
                    self.last_clipboard_image_path = saved
                    self.last_clipboard_image_time = time.time()
                    if self.pending_files:
                        files = self.pending_files
                        self.pending_files = []
                        self.task_list.insertItem(0, f"📷 自动结合刚复制的截图需求（{len(files)} 个文件）")
                        self._trigger_batch(files, None, requirement_image=saved)
                        self.update_status(f"⚙️ 正在识别截图需求（{len(files)} 个文件）...", "#ffaa00")
                return

        text = self.clipboard.text().strip()
        if not text: return

        # 【极其重要】只要剪贴板变动，立刻打上新鲜的时间戳；新的文字覆盖旧的截图记录
        self.last_clipboard_time = time.time()
        self.last_clipboard_image_path = None

        if INTENT_KEYWORDS.search(text) and self.pending_files:
            files = self.pending_files
            self.pending_files = []
            self._trigger_batch(files, text)
            self.update_status(f"⚙️ 正在解析（{len(files)} 个文件）...", "#ffaa00")

    def manual_read_clipboard(self):
        """【手动兜底】防止被输入法拦截信号；支持文字需求或聊天截图。"""
        if not self.pending_files:
            QMessageBox.warning(self, "提示", "请先拖入一个或多个文件！")
            return

        mime = self.clipboard.mimeData()
        if mime is not None and mime.hasImage() and not self.clipboard.image().isNull():
            saved = _save_clipboard_image(self.clipboard.image())
            if saved:
                self.last_clipboard_image_path = saved
                self.last_clipboard_image_time = time.time()
                self.task_list.addItem("📷 手动捕获：剪贴板截图需求")
                files = self.pending_files
                self.pending_files = []
                self._trigger_batch(files, None, requirement_image=saved)
                self.update_status(f"⚙️ 正在识别截图需求（{len(files)} 个文件）...", "#ffaa00")
                return

        text = self.clipboard.text().strip()
        if not text:
            QMessageBox.warning(self, "提示", "剪贴板是空的，请去微信复制客户的文字要求或截图。")
            return

        self.task_list.addItem(f"📋 手动捕获：{text}")
        files = self.pending_files
        self.pending_files = []
        self._trigger_batch(files, text)
        self.update_status(f"⚙️ 正在解析（{len(files)} 个文件）...", "#ffaa00")

    def dragEnterEvent(self, event):
        """【拖拽进入】让拖拽区变绿高亮"""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.drop_area.setStyleSheet("QLabel { color: #00ff00; border: 2px solid #00ff00; background-color: rgba(0, 50, 0, 100); border-radius: 10px; padding: 20px; }")

    def dragLeaveEvent(self, event):
        """【拖拽离开】恢复默认样式"""
        self.reset_drop_area()

    def dropEvent(self, event):
        """【拖拽释放】接收一次拖入的全部文件（仅文件，忽略文件夹）"""
        self.reset_drop_area()
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.toLocalFile()]
            paths = [p for p in paths if Path(p).is_file()]
            if not paths:
                return

            added = []
            for file_path in paths:
                if file_path not in self.pending_files:
                    self.pending_files.append(file_path)
                    added.append(file_path)
            for file_path in added:
                self.task_list.insertItem(0, f"📥 已接收：{Path(file_path).name}")

            # 先检查剪贴板里有没有新鲜的文字需求；没有则看是否有新鲜的截图需求
            clip_text = self.clipboard.text().strip()
            current_time = time.time()
            image_path = self.last_clipboard_image_path
            has_recent_image = (
                bool(image_path) and Path(image_path).is_file()
                and (current_time - self.last_clipboard_image_time < CLIPBOARD_TIMEOUT)
            )
            if INTENT_KEYWORDS.search(clip_text) and (current_time - self.last_clipboard_time < CLIPBOARD_TIMEOUT):
                files = self.pending_files
                self.pending_files = []
                self.task_list.addItem(f"📋 自动结合刚复制的需求：{clip_text}（{len(files)} 个文件）")
                self._trigger_batch(files, clip_text)
                self.update_status(f"⚙️ 正在解析（{len(files)} 个文件）...", "#ffaa00")
            elif has_recent_image:
                files = self.pending_files
                self.pending_files = []
                self.task_list.addItem(f"📷 自动结合刚复制的截图需求（{len(files)} 个文件）")
                self._trigger_batch(files, None, requirement_image=image_path)
                self.update_status(f"⚙️ 正在识别截图需求（{len(files)} 个文件）...", "#ffaa00")
            else:
                # 没有关键词或复制时间超过 15 秒（历史脏数据），走黄灯等待需求文字
                self.update_status(f"🟡 等待需求文字（待处理 {len(self.pending_files)} 个文件）", "#ffff00")

            event.acceptProposedAction()

    def _trigger_batch(self, files: list[str], text: str | None = None, requirement_image: str | None = None):
        """为队列里的每个文件各启动一个后台任务（共享同一份需求文字或截图）。"""
        for file_path in files:
            self.trigger_processing(file_path, text, requirement_image=requirement_image)

    # ==========================================
    # 线程调度与 UI 更新
    # ==========================================
    def trigger_processing(self, file_path, text=None, requirement_image=None):
        """【启动后厨】把任务丢进集合，并启动它"""
        worker = ParseWorker(file_path, text, requirement_image=requirement_image)
        worker.result_ready.connect(self.on_parse_finished)
        worker.confirm_requested.connect(self.on_confirm_requested)
        # 监听 QThread 内置 finished：在 run() 完全结束后（含 finally 收尾）再由主线程清理引用
        worker.finished.connect(self._on_worker_finished)
        self._workers.add(worker)
        worker.start()

    def _on_worker_finished(self):
        """【线程收尾】线程真正结束后从集合移除并安排销毁，避免 QThread 运行中被 GC 崩溃"""
        worker = self.sender()
        if isinstance(worker, (ParseWorker, ReprintWorker)):
            self._workers.discard(worker)
            worker.deleteLater()

    def on_confirm_requested(self, data: dict):
        """【主线程侧】收到工作线程的确认请求，加入队列依次处理。"""
        worker = self.sender()
        self._confirm_queue.append((worker, data))
        self._show_next_confirm()

    def _show_next_confirm(self):
        """【确认框排队】同一时间只显示一个确认框，其余排队等待。"""
        if self._confirm_active or not self._confirm_queue:
            return
        self._confirm_active = True
        try:
            while self._confirm_queue:
                worker, data = self._confirm_queue.popleft()
                if not isinstance(worker, ParseWorker) or not worker.isRunning():
                    continue  # 线程已结束/被中断，跳过
                self.update_status("🟡 等待确认打印...", "#ffaa00")
                dialog = ConfirmPrintDialog(data, self)
                accepted = dialog.exec_() == QDialog.Accepted
                customer = dialog.customer_name if accepted else ""
                worker.provide_confirm_result(
                    accepted, customer, dialog.copies, dialog.color, dialog.sides, dialog.printer,
                )
                if accepted:
                    self.update_status("⚙️ 正在打印...", "#ffaa00")
                else:
                    self.update_status("🟢 等待下一单", "#00ff00")
        finally:
            self._confirm_active = False

    @staticmethod
    def _order_line(res: dict) -> str:
        """拼装任务列表里展示的订单信息行（无订单时返回空字符串）。"""
        order_no = res.get("order_no")
        if not order_no:
            return ""
        parts = [f"订单 {order_no}"]
        pages = res.get("pages")
        price = res.get("total_price")
        if pages is not None:
            parts.append(f"共 {pages} 页")
        if price is not None:
            parts.append(f"¥{price:.2f}")
        return "   ↳ " + " | ".join(parts) + "\n"

    def on_parse_finished(self, res, status_msg, status_code):
        """【回调主线程】子线程干完活了，通知 UI 更新"""
        if status_code == "failed":
            self.update_status(f"🔴 {status_msg}", "#ff3333")
            self.task_list.insertItem(0, f"❌ 失败：{status_msg}")
            return
        elif status_code == "ignored":
            self.update_status("🟢 等待下一单", "#00ff00")
            self.task_list.insertItem(0, f"⏭️ {status_msg}")
            return
        elif status_code == "cancelled":
            self.update_status("🟢 等待下一单", "#00ff00")
            file_name = res.get("file", "") if isinstance(res, dict) else ""
            self.task_list.insertItem(0, f"⏹️ 已取消：{file_name or status_msg}")
            return
        elif status_code in ("fallback", "saved"):
            if status_code == "saved":
                # 模式 A：无实体打印机，文件已保存到桌面（属于正常完成，用蓝灯区分）
                self.update_status(f"🔵 {status_msg}", "#33ccff")
                icon = "💾"
            else:
                self.update_status(f"🟡 {status_msg}", "#ffaa00")
                icon = "⚠️"
            item_text = (
                f"{icon} {res['file']}\n"
                f"   ↳ {res['copies']}份 | {res['color']} | {res['sides']} | {res['source']}\n"
                f"{self._order_line(res)}"
                f"   ↳ 输出: {res['print_msg']}"
            )
            self.task_list.insertItem(0, item_text)
            return

        # 成功状态（绿灯）
        self.update_status("🟢 等待下一单", "#00ff00")
        item_text = (
            f"✅ {res['file']}\n"
            f"   ↳ {res['copies']}份 | {res['color']} | {res['sides']} | {res['source']}\n"
            f"{self._order_line(res)}"
            f"   ↳ 输出: {res['print_msg']}"
        )
        self.task_list.insertItem(0, item_text)

    def update_status(self, text, color):
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color}; font-weight: bold; font-size: 14px;")

    def reset_drop_area(self):
        self.drop_area.setStyleSheet("""
            QLabel { color: #aaa; font-size: 13px; font-weight: bold;
                border: 2px dashed #555; border-radius: 10px; padding: 20px;
                background-color: rgba(40, 40, 45, 150); }
        """)

    # ==========================================
    # 窗口拖动、边缘缩放与快捷键
    # ==========================================
    def resizeEvent(self, event):
        """窗口大小变化时同步内部承载面板，保证内容随窗口缩放。"""
        super().resizeEvent(event)
        if hasattr(self, "main_widget"):
            self.main_widget.setGeometry(
                WINDOW_SHADOW_MARGIN, WINDOW_SHADOW_MARGIN,
                max(0, self.width() - WINDOW_SHADOW_MARGIN * 2),
                max(0, self.height() - WINDOW_SHADOW_MARGIN * 2),
            )

    def _resize_edges_at(self, pos) -> tuple[bool, bool, bool, bool]:
        """判断鼠标位置靠近面板哪条边/角，返回 (左, 右, 上, 下)。"""
        rect = self.main_widget.geometry()
        x, y = pos.x(), pos.y()
        left = x <= rect.left() + WINDOW_RESIZE_MARGIN
        right = x >= rect.right() + 1 - WINDOW_RESIZE_MARGIN
        top = y <= rect.top() + WINDOW_RESIZE_MARGIN
        bottom = y >= rect.bottom() + 1 - WINDOW_RESIZE_MARGIN
        return left, right, top, bottom

    @staticmethod
    def _cursor_for_edges(edges: tuple[bool, bool, bool, bool]):
        left, right, top, bottom = edges
        if (left and top) or (right and bottom):
            return Qt.SizeFDiagCursor
        if (right and top) or (left and bottom):
            return Qt.SizeBDiagCursor
        if left or right:
            return Qt.SizeHorCursor
        if top or bottom:
            return Qt.SizeVerCursor
        return Qt.ArrowCursor

    def _update_resize_cursor(self, pos):
        cursor = self._cursor_for_edges(self._resize_edges_at(pos))
        if cursor == Qt.ArrowCursor:
            self.unsetCursor()
        else:
            self.setCursor(cursor)

    def _perform_resize(self, global_pos):
        """根据按下时的几何与鼠标位移计算新窗口矩形（支持四条边与四个角）。"""
        if self._resize_edges is None or self._resize_start_geom is None or self._resize_start_global is None:
            return
        left, right, top, bottom = self._resize_edges
        start = self._resize_start_geom
        dx = global_pos.x() - self._resize_start_global.x()
        dy = global_pos.y() - self._resize_start_global.y()
        new_left, new_top = start.left(), start.top()
        new_right, new_bottom = start.right(), start.bottom()
        if left:
            new_left = min(start.left() + dx, start.right() - (WINDOW_MIN_WIDTH - 1))
        if right:
            new_right = max(start.right() + dx, start.left() + (WINDOW_MIN_WIDTH - 1))
        if top:
            new_top = min(start.top() + dy, start.bottom() - (WINDOW_MIN_HEIGHT - 1))
        if bottom:
            new_bottom = max(start.bottom() + dy, start.top() + (WINDOW_MIN_HEIGHT - 1))
        self.setGeometry(
            new_left, new_top,
            new_right - new_left + 1, new_bottom - new_top + 1,
        )

    def _save_window_size(self):
        """把当前窗口宽高写入 settings.json，下次启动自动恢复。"""
        try:
            data = load_user_settings()
            data["window_size"] = [self.width(), self.height()]
            save_user_settings(data)
        except OSError:
            log.debug("保存窗口大小失败", exc_info=True)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            edges = self._resize_edges_at(event.pos())
            if any(edges):
                # 按在边缘/角落：开始缩放而不是拖动窗口
                self._resize_edges = edges
                self._resize_start_global = event.globalPos()
                self._resize_start_geom = self.geometry()
                self.drag_position = None
                self.setCursor(self._cursor_for_edges(edges))
                event.accept()
                return
            self._resize_edges = None
            self.drag_position = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._resize_edges is not None and (event.buttons() & Qt.LeftButton):
            self._perform_resize(event.globalPos())
            event.accept()
            return
        if event.buttons() == Qt.LeftButton and self.drag_position:
            self.move(event.globalPos() - self.drag_position)
            event.accept()
            return
        if not event.buttons():
            self._update_resize_cursor(event.pos())

    def mouseReleaseEvent(self, event):
        if self._resize_edges is not None:
            self._resize_edges = None
            self._save_window_size()
            self._update_resize_cursor(event.pos())
            event.accept()
            return
        if self.drag_position is not None:
            self.drag_position = None
            event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape: 
            self.hide()
            
    def closeEvent(self, event):
        if not self.is_quitting:
            event.ignore()
            self.hide()


def setup_gui_logging():
    """【日志落文件】GUI 用 pythonw 启动时没有控制台，日志写入 logs/app.log 便于排查。"""
    handlers = []
    try:
        DEFAULT_LOG_DIR.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            DEFAULT_LOG_DIR / "app.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8",
        ))
    except OSError:
        pass
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


_SINGLE_INSTANCE_MUTEX = None


def acquire_single_instance(name: str = "Local\\AIPrintShop_GuiInstance") -> bool:
    """【单实例保护】已有 GUI 进程在运行时返回 False；非 Windows/无 pywin32 时直接放行。"""
    global _SINGLE_INSTANCE_MUTEX
    try:
        import win32api
        import win32event
    except ImportError:
        return True
    handle = win32event.CreateMutex(None, False, name)
    result = win32event.WaitForSingleObject(handle, 0)
    if result in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
        _SINGLE_INSTANCE_MUTEX = handle
        return True
    win32api.CloseHandle(handle)
    return False


def release_single_instance() -> None:
    """释放单实例互斥量（进程退出时系统也会自动释放）。"""
    global _SINGLE_INSTANCE_MUTEX
    if _SINGLE_INSTANCE_MUTEX is not None:
        try:
            import win32api
            import win32event
            win32event.ReleaseMutex(_SINGLE_INSTANCE_MUTEX)
            win32api.CloseHandle(_SINGLE_INSTANCE_MUTEX)
        except Exception:
            pass
        _SINGLE_INSTANCE_MUTEX = None


# ==========================================
# 主程序入口
# ==========================================
def main() -> int:
    setup_gui_logging()

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)

    app = QApplication(sys.argv)
    if not acquire_single_instance():
        logging.getLogger("floating_window").warning("检测到已有实例在运行，本次启动退出")
        QMessageBox.information(None, "AI 打印管家", "AI打印管家已经在运行，请查看桌面悬浮窗或右下角托盘图标。")
        return 0

    app.setQuitOnLastWindowClosed(False)
    try:
        window = FloatingWindow()
        window.show()
        return app.exec_()
    finally:
        release_single_instance()


if __name__ == '__main__':
    sys.exit(main())