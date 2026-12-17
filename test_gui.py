"""GUI 对话框离屏自动化测试（无需真实桌面与实体打印机）。"""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt5.QtWidgets")

from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def fw(qapp):
    try:
        import floating_window
    except ImportError as exc:  # 非 Windows / 缺 pywin32 环境跳过
        pytest.skip(f"GUI 模块不可用：{exc}")
    yield floating_window


def test_confirm_dialog_recalculates_price_and_printer(fw):
    data = {
        "order_no": "20261217-001",
        "file": "合同.pdf",
        "pages": 3,
        "copies": 1,
        "color": "mono",
        "sides": "single",
        "requirement": "打印",
        "prices": {
            ("mono", "single"): 0.5,
            ("mono", "double"): 0.8,
            ("color", "single"): 2.0,
            ("color", "double"): 3.5,
        },
        "printers": ["前台黑白", "前台彩打"],
    }
    dialog = fw.ConfirmPrintDialog(data)
    assert "¥1.50" in dialog.info_label.text()

    dialog.copies_spin.setValue(2)
    dialog.color_combo.setCurrentIndex(dialog.color_combo.findData("color"))
    dialog.sides_combo.setCurrentIndex(dialog.sides_combo.findData("double"))
    dialog.printer_combo.setCurrentIndex(dialog.printer_combo.findData("前台彩打"))
    assert "¥14.00" in dialog.info_label.text()  # 3.5 × 2张 × 2份
    assert dialog.copies == 2
    assert dialog.color == "color" and dialog.sides == "double"
    assert dialog.printer == "前台彩打"

    dialog.customer_edit.setText("王五")
    dialog._on_accept()
    assert dialog.result() == QDialog.Accepted
    assert dialog.customer_name == "王五"


def test_settings_dialog_saves_all_fields(fw, monkeypatch):
    captured = {}
    monkeypatch.setattr(fw, "load_user_settings", lambda: {"keep_me": 1})
    monkeypatch.setattr(fw, "save_user_settings", lambda data: captured.update(data))
    monkeypatch.setattr(fw, "default_config", lambda: fw.config)
    monkeypatch.setattr(fw.global_print_engine, "set_preferred_printer", lambda name: None)
    monkeypatch.setattr(fw, "config", fw.config)

    dialog = fw.SettingsDialog()
    dialog.ollama_model_edit.setText("qwen-custom")
    dialog.ollama_timeout_spin.setValue(12.5)
    dialog.ollama_retries_spin.setValue(2)
    dialog.auto_confirm_check.setChecked(False)
    dialog.price_spins[("mono", "single")].setValue(1.25)
    dialog._save()

    assert dialog.result() == QDialog.Accepted
    assert captured["keep_me"] == 1
    assert captured["ollama_model"] == "qwen-custom"
    assert captured["ollama_timeout"] == 12.5
    assert captured["ollama_retries"] == 2
    assert captured["prices"]["mono_single"] == 1.25
    assert captured["auto_confirm"] is False


def test_orders_dialog_search_paid_price_cancel_reprint(fw, tmp_path, monkeypatch):
    from orders import ORDER_CANCELLED, ORDER_PRINTED
    from quote import calc_quote
    from settings import default_config
    from watch_print import PrintIntent

    cfg = default_config(db_path=tmp_path / "app.db")
    monkeypatch.setattr(fw, "config", cfg)
    db = fw.OrderDB(cfg.db_path)
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    order_no = db.create_order(
        file_name="合同.pdf", file_path=str(tmp_path / "合同.pdf"), requirement="打印",
        intent=intent, quote=calc_quote(2, 1, "mono", "single"), customer="张三",
    )
    db.set_status(order_no, ORDER_PRINTED)
    db.close()

    dialog = fw.OrdersDialog()
    try:
        assert dialog.order_list.count() == 1
        dialog.search_edit.setText("不存在")
        assert dialog.order_list.count() == 0
        dialog.search_edit.setText("张三")
        assert dialog.order_list.count() == 1

        dialog.order_list.setCurrentRow(0)
        dialog.mark_paid()
        assert dialog.orders_db.get_order(order_no)["paid"] == 1

        monkeypatch.setattr(fw.QInputDialog, "getDouble", lambda *a, **k: (9.5, True))
        dialog.order_list.setCurrentRow(0)
        dialog.update_price()
        assert dialog.orders_db.get_order(order_no)["total_price"] == 9.5

        monkeypatch.setattr(fw.QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
        dialog.order_list.setCurrentRow(0)
        dialog.cancel_order()
        assert dialog.orders_db.get_order(order_no)["status"] == ORDER_CANCELLED

        emitted = []
        dialog.reprint_requested.connect(emitted.append)
        dialog.order_list.setCurrentRow(0)
        dialog.request_reprint()
        assert emitted == [order_no]
    finally:
        dialog.orders_db.close()


def test_floating_window_resize_by_edges_and_persist(fw, monkeypatch):
    from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
    from PyQt5.QtGui import QMouseEvent

    saved = []

    def fake_load():
        return {"window_size": [360, 520], "keep": 1}

    monkeypatch.setattr(fw, "load_user_settings", fake_load)
    monkeypatch.setattr(fw, "save_user_settings", lambda data: saved.append(dict(data)))
    monkeypatch.setattr(fw.FloatingWindow, "_start_health_check", lambda self: None)
    monkeypatch.setattr(fw.FloatingWindow, "init_tray", lambda self: None)
    monkeypatch.setattr(fw.FloatingWindow, "init_clipboard", lambda self: None)

    win = fw.FloatingWindow()
    try:
        win.show()
        # 启动时恢复上次保存的尺寸，内部面板同步缩放
        assert (win.width(), win.height()) == (360, 520)
        assert win.minimumSize().width() == fw.WINDOW_MIN_WIDTH
        assert win.main_widget.width() == 360 - fw.WINDOW_SHADOW_MARGIN * 2
        assert win.main_widget.height() == 520 - fw.WINDOW_SHADOW_MARGIN * 2

        # 右下角按下 → 拖动放大
        start = QPoint(win.width() - 12, win.height() - 12)
        assert win._resize_edges_at(start) == (False, True, False, True)
        global_start = win.mapToGlobal(start)
        win.mousePressEvent(QMouseEvent(
            QEvent.MouseButtonPress, QPointF(start), QPointF(global_start),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        ))
        assert win._resize_edges == (False, True, False, True)

        target = start + QPoint(40, 60)
        win.mouseMoveEvent(QMouseEvent(
            QEvent.MouseMove, QPointF(target), QPointF(global_start + QPoint(40, 60)),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
        ))
        assert (win.width(), win.height()) == (400, 580)
        assert win.main_widget.width() == 400 - fw.WINDOW_SHADOW_MARGIN * 2

        win.mouseReleaseEvent(QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(target), QPointF(global_start + QPoint(40, 60)),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        ))
        assert saved[-1]["window_size"] == [400, 580]
        assert saved[-1]["keep"] == 1

        # 继续往左上拖超过下限 → 不能小于最小尺寸
        smaller_start = QPoint(win.width() - 12, win.height() - 12)
        global_small = win.mapToGlobal(smaller_start)
        win.mousePressEvent(QMouseEvent(
            QEvent.MouseButtonPress, QPointF(smaller_start), QPointF(global_small),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        ))
        win.mouseMoveEvent(QMouseEvent(
            QEvent.MouseMove, QPointF(0, 0), QPointF(global_small + QPoint(-800, -800)),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
        ))
        assert win.width() == fw.WINDOW_MIN_WIDTH
        assert win.height() == fw.WINDOW_MIN_HEIGHT
        win.mouseReleaseEvent(QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(0, 0), QPointF(global_small + QPoint(-800, -800)),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        ))
    finally:
        win.close()
        win.deleteLater()
