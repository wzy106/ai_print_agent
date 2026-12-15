import sys
import re
import time
import logging
import threading
import pythoncom
from collections import deque
from pathlib import Path
from PyQt5.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QListWidget,
    QPushButton, QMenu, QAction, QSystemTrayIcon, QGraphicsDropShadowEffect, QMessageBox,
    QDialog, QFormLayout, QLineEdit, QComboBox, QFileDialog, QDialogButtonBox,
    QListWidgetItem,
)
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QPixmap
from logging.handlers import RotatingFileHandler

# ==========================================
# 依赖导入与全局配置
# ==========================================
from settings import DEFAULT_LOG_DIR, default_config, load_user_settings, save_user_settings
from watch_print import PrintLogDB, fetch_ollama_models, model_installed
from pipeline import ConfirmDecision, process_file
from orders import (
    OrderDB, ORDER_CANCELLED, ORDER_FAILED, ORDER_PENDING,
    ORDER_PICKED, ORDER_PRINTED, ORDER_STATUS_LABELS,
)
from print_engine import PrintEngine

# 【全局单例】整个应用生命周期只实例化一次打印引擎，避免每次处理文件时重复探测环境、读注册表。
global_print_engine = PrintEngine()

# 全局配置：与后台监控共用 settings.default_config()，默认值只维护一处
config = default_config()

# 意图关键词正则：用于过滤剪贴板里的垃圾信息，只有包含这些词才认为是“打印需求”
INTENT_KEYWORDS = re.compile(r"(打印|彩|黑白|单面|双面|\d+份|[一二两三四五六七八九十]+份)")

# 时间窗口（秒）：如果剪贴板变动超过这个时间，就认为是历史脏数据，不再与拖拽的文件绑定
CLIPBOARD_TIMEOUT = 15.0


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

    def __init__(self, file_path: str, requirement_text: str = None):
        super().__init__()
        self.file_path = file_path
        self.requirement_text = requirement_text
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
            # 委托共享 pipeline：文字需求优先 → 正则/模型解析 → 报价确认 → 打印 → 落库
            result = process_file(
                path, config, global_print_engine, db,
                requirement_text=self.requirement_text,
                cancel_check=self.isInterruptionRequested,
                confirm_callback=self._request_confirm,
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
            "requirement": self.requirement_text or "",
        }
        self._confirm_event.clear()
        self.confirm_requested.emit(data)
        while not self._confirm_event.wait(0.2):
            if self.isInterruptionRequested():
                return ConfirmDecision(False, "")
        return self._confirm_result

    def provide_confirm_result(self, confirmed: bool, customer: str = "") -> None:
        """【主线程侧】确认框关闭后，把结果交还给等待中的工作线程。"""
        self._confirm_result = ConfirmDecision(confirmed, customer)
        self._confirm_event.set()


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
    """【设置面板】选择监控目录与指定打印机，保存到 settings.json 并即时生效。"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("打印管家设置")
        self.resize(420, 160)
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
        index = self.printer_combo.findData(config.printer_name or "")
        if index >= 0:
            self.printer_combo.setCurrentIndex(index)
        form.addRow("指定打印机", self.printer_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _browse_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择监控目录", self.dir_edit.text())
        if path:
            self.dir_edit.setText(path)

    def _save(self):
        data = load_user_settings()
        data["watch_dir"] = self.dir_edit.text().strip()
        data["printer_name"] = self.printer_combo.currentData() or ""
        try:
            save_user_settings(data)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", f"无法写入设置文件：{exc}")
            return

        # 重新加载全局配置并即时生效
        global config
        config = default_config()
        global_print_engine.set_preferred_printer(config.printer_name)
        self.accept()


# ==========================================
# 核心类 3：打印前确认与订单台账
# ==========================================
class ConfirmPrintDialog(QDialog):
    """【打印前确认】展示订单号、页数、份数、价格与首页缩略图，确认后才真正出纸。"""
    def __init__(self, data: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("打印前确认")
        self.resize(380, 470)
        self.customer_name = ""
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
            thumb.setPixmap(pixmap.scaled(240, 240, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            thumb.setText("📄 暂无预览图")
            thumb.setStyleSheet("color: #888; font-size: 13px; padding: 20px;")
        layout.addWidget(thumb)

        color_text = "彩色" if data.get("color") == "color" else "黑白"
        sides_text = "双面" if data.get("sides") == "double" else "单面"
        info = QLabel(
            f"页数：{data.get('pages')} 页    份数：{data.get('copies')} 份\n"
            f"颜色：{color_text}    单双面：{sides_text}\n"
            f"用纸：每份约 {data.get('sheets')} 张    单价：¥{data.get('unit_price', 0):.2f}/张\n"
            f"预计金额：¥{data.get('total_price', 0):.2f}"
        )
        info.setStyleSheet("font-size: 13px; padding: 6px 0;")
        layout.addWidget(info)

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

    def _on_accept(self):
        self.customer_name = self.customer_edit.text().strip()
        self.accept()


class OrdersDialog(QDialog):
    """【订单台账】查看订单、按状态筛选，并把已打印订单标记为已取件。"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("订单台账")
        self.resize(580, 470)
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
        top.addStretch()
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.refresh)
        top.addWidget(refresh_btn)
        layout.addLayout(top)

        self.summary_label = QLabel("")
        layout.addWidget(self.summary_label)

        self.order_list = QListWidget()
        self.order_list.setWordWrap(True)
        layout.addWidget(self.order_list)

        bottom = QHBoxLayout()
        picked_btn = QPushButton("标记已取件")
        picked_btn.clicked.connect(self.mark_picked)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(picked_btn)
        bottom.addStretch()
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        self.refresh()

    def refresh(self):
        self.order_list.clear()
        status = self.filter_combo.currentData()
        rows = self.orders_db.list_orders(status=status, limit=200)
        for row in rows:
            label = ORDER_STATUS_LABELS.get(row["status"], row["status"])
            customer = row["customer"] or "-"
            color_text = "彩色" if row["color"] == "color" else "黑白"
            sides_text = "双面" if row["sides"] == "double" else "单面"
            created = str(row["created_at"])[:19].replace("T", " ")
            text = (
                f"{row['order_no']}  [{label}]  客户: {customer}\n"
                f"   {row['file_name']} | {row['pages']}页×{row['copies']}份 | {color_text}{sides_text}"
                f" | ¥{row['total_price']:.2f} | {created}"
            )
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, row["order_no"])
            item.setData(Qt.UserRole + 1, row["status"])
            self.order_list.addItem(item)
        pending = len(self.orders_db.list_orders(status=ORDER_PRINTED, limit=500))
        self.summary_label.setText(f"当前显示 {len(rows)} 单；已打印待取 {pending} 单")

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
        self.resize(340, 480)
        self.setFocusPolicy(Qt.StrongFocus)

        self.main_widget = QWidget(self)
        self.main_widget.setGeometry(10, 10, 320, 460)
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
        self.manual_btn = QPushButton("📋 手动读取剪贴板文字")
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

    def open_settings(self):
        """打开设置对话框（监控目录 / 指定打印机）。"""
        SettingsDialog(self).exec_()

    def open_orders(self):
        """打开订单台账对话框（筛选状态、标记已取件）。"""
        dialog = OrdersDialog(self)
        dialog.exec_()
        dialog.orders_db.close()

    def init_clipboard(self):
        """【初始化剪贴板监听】一旦系统剪贴板发生改变，立刻触发"""
        self.clipboard = QApplication.clipboard()
        self.clipboard.dataChanged.connect(self.on_clipboard_changed)

    def init_tray(self):
        """【初始化系统托盘】在右下角任务栏生成图标"""
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(self.style().standardIcon(self.style().SP_ComputerIcon))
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
        """【自动监听】剪贴板变化触发，如果有需求文字且有待处理文件，立刻批量绑定"""
        text = self.clipboard.text().strip()
        if not text: return

        # 【极其重要】只要剪贴板变动，立刻打上新鲜的时间戳
        self.last_clipboard_time = time.time()

        if INTENT_KEYWORDS.search(text) and self.pending_files:
            files = self.pending_files
            self.pending_files = []
            self._trigger_batch(files, text)
            self.update_status(f"⚙️ 正在解析（{len(files)} 个文件）...", "#ffaa00")

    def manual_read_clipboard(self):
        """【手动兜底】防止被输入法拦截信号"""
        if not self.pending_files:
            QMessageBox.warning(self, "提示", "请先拖入一个或多个文件！")
            return

        text = self.clipboard.text().strip()
        if not text:
            QMessageBox.warning(self, "提示", "剪贴板是空的，请去微信复制客户的文字要求。")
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

            # 先检查剪贴板里有没有关键词，以及这个复制动作是否发生在 15 秒以内
            clip_text = self.clipboard.text().strip()
            current_time = time.time()
            if INTENT_KEYWORDS.search(clip_text) and (current_time - self.last_clipboard_time < CLIPBOARD_TIMEOUT):
                files = self.pending_files
                self.pending_files = []
                self.task_list.addItem(f"📋 自动结合刚复制的需求：{clip_text}（{len(files)} 个文件）")
                self._trigger_batch(files, clip_text)
                self.update_status(f"⚙️ 正在解析（{len(files)} 个文件）...", "#ffaa00")
            else:
                # 没有关键词或复制时间超过 15 秒（历史脏数据），走黄灯等待需求文字
                self.update_status(f"🟡 等待需求文字（待处理 {len(self.pending_files)} 个文件）", "#ffff00")

            event.acceptProposedAction()

    def _trigger_batch(self, files: list[str], text: str | None = None):
        """为队列里的每个文件各启动一个后台任务（共享同一份需求文字）。"""
        for file_path in files:
            self.trigger_processing(file_path, text)

    # ==========================================
    # 线程调度与 UI 更新
    # ==========================================
    def trigger_processing(self, file_path, text=None):
        """【启动后厨】把任务丢进集合，并启动它"""
        worker = ParseWorker(file_path, text)
        worker.result_ready.connect(self.on_parse_finished)
        worker.confirm_requested.connect(self.on_confirm_requested)
        # 监听 QThread 内置 finished：在 run() 完全结束后（含 finally 收尾）再由主线程清理引用
        worker.finished.connect(self._on_worker_finished)
        self._workers.add(worker)
        worker.start()

    def _on_worker_finished(self):
        """【线程收尾】线程真正结束后从集合移除并安排销毁，避免 QThread 运行中被 GC 崩溃"""
        worker = self.sender()
        if isinstance(worker, ParseWorker):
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
                worker.provide_confirm_result(accepted, customer)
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
    # 窗口拖动与快捷键
    # ==========================================
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_position = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()
            
    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton and self.drag_position:
            self.move(event.globalPos() - self.drag_position)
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