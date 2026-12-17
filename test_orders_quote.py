import sqlite3
from pathlib import Path

import pytest
from pypdf import PdfWriter

from orders import (
    ORDER_CANCELLED, ORDER_FAILED, ORDER_PICKED, ORDER_PRINTED, OrderDB, export_orders_csv,
)
from pipeline import ConfirmDecision, ProcessResult, process_file
from quote import build_quote, calc_quote, count_pdf_pages
from settings import default_config
from watch_print import PrintIntent, PrintLogDB


def _make_pdf(path: Path, pages: int) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    with open(path, "wb") as f:
        writer.write(f)
    return path


class FakeEngine:
    def __init__(self, work_dir: Path, pages: int = 2, status: str = "success", mode: str = "B"):
        self.prepared = work_dir / "prepared.pdf"
        _make_pdf(self.prepared, pages)
        self.status = status
        self.mode = mode
        self.executed = False
        self.prepared_passed = None
        self.executed_intent = None
        self.printer_passed = None

    def prepare_pdf(self, path):
        return str(self.prepared)

    def execute(self, path, intent, prepared_pdf=None, printer=None):
        self.executed = True
        self.prepared_passed = prepared_pdf
        self.executed_intent = intent
        self.printer_passed = printer
        return ProcessResult(status=self.status, mode=self.mode, message="ok")


def test_calc_quote_pricing():
    mono_double = calc_quote(pages=3, copies=2, color="mono", sides="double")
    assert mono_double.sheets == 2          # ceil(3/2)
    assert mono_double.unit_price == 0.8
    assert mono_double.total_price == 3.2   # 0.8 × 2张 × 2份

    color_single = calc_quote(pages=5, copies=1, color="color", sides="single")
    assert color_single.sheets == 5
    assert color_single.total_price == 10.0


def test_build_quote_counts_pages_and_preview(tmp_path):
    pdf_path = _make_pdf(tmp_path / "doc.pdf", 4)
    intent = PrintIntent(need_print=True, copies=2, color="mono", sides="single")

    quote = build_quote(pdf_path, intent, pdf_path, tmp_path, make_preview=False)
    assert count_pdf_pages(pdf_path) == 4
    assert quote.pages == 4
    assert quote.total_price == 4.0  # 0.5 × 4页 × 2份
    assert quote.thumbnail_path is None

    preview = build_quote(pdf_path, intent, pdf_path, tmp_path, make_preview=True)
    assert preview.thumbnail_path and Path(preview.thumbnail_path).exists()


def test_orderdb_create_status_and_customer(tmp_path):
    db = OrderDB(tmp_path / "orders.db")
    intent = PrintIntent(need_print=True, copies=2, color="color", sides="double")
    quote = calc_quote(3, 2, "color", "double")

    no1 = db.create_order(
        file_name="a.pdf", file_path="C:/a.pdf", requirement="彩印双面",
        intent=intent, quote=quote,
    )
    no2 = db.create_order(
        file_name="b.pdf", file_path="C:/b.pdf", requirement="",
        intent=intent, quote=quote,
    )
    assert no1.endswith("-001") and no2.endswith("-002")

    db.update_customer(no1, "张三")
    db.set_status(no1, ORDER_PRINTED)
    rows = db.list_orders(status=ORDER_PRINTED)
    assert len(rows) == 1
    row = rows[0]
    assert row["order_no"] == no1
    assert row["customer"] == "张三"
    assert row["pages"] == 3 and row["copies"] == 2
    assert row["total_price"] == quote.total_price

    db.set_status(no1, ORDER_PICKED)
    assert db.get_order(no1)["status"] == ORDER_PICKED
    assert db.list_orders(status=ORDER_PRINTED) == []
    db.close()


def test_pipeline_confirm_cancel_marks_order_cancelled(tmp_path):
    target = tmp_path / "合同_2份_彩印_双面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    engine = FakeEngine(tmp_path, pages=3)
    seen = {}

    def cancel_confirm(quote, order_no):
        seen["order_no"] = order_no
        seen["total"] = quote.total_price
        return ConfirmDecision(False, "")

    result = process_file(
        target, default_config(db_path=db_path), engine, db,
        confirm_callback=cancel_confirm, orders_db=orders,
    )

    assert result.status == "cancelled"
    assert result.order_no == seen["order_no"]
    assert result.quote.pages == 3
    assert seen["total"] == 14.0  # 彩印双面 3.5/张 × 2张 × 2份
    assert engine.executed is False
    assert not engine.prepared.exists()

    order = orders.get_order(result.order_no)
    assert order["status"] == ORDER_CANCELLED

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM print_logs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row["status"] == "cancelled"
    assert row["order_no"] == result.order_no
    orders.close()
    db.close()


def test_pipeline_confirm_accept_records_customer_and_printed(tmp_path):
    target = tmp_path / "文档_1份_黑白_单面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    engine = FakeEngine(tmp_path, pages=2, status="success", mode="B")

    result = process_file(
        target, default_config(db_path=db_path), engine, db,
        confirm_callback=lambda quote, order_no: ConfirmDecision(True, "李四"),
        orders_db=orders,
    )

    assert result.status == "success"
    assert engine.executed is True
    assert engine.prepared_passed is not None
    assert result.quote.total_price == 1.0  # 黑白单面 0.5 × 2页 × 1份

    order = orders.get_order(result.order_no)
    assert order["status"] == ORDER_PRINTED
    assert order["customer"] == "李四"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM print_logs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row["status"] == "success"
    assert row["order_no"] == result.order_no
    orders.close()
    db.close()


# 6. 重试幂等与永久失败（本轮稳定性修复）
def test_orderdb_find_failed_and_reopen(tmp_path):
    db = OrderDB(tmp_path / "orders.db")
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    quote = calc_quote(2, 1, "mono", "single")
    order_no = db.create_order(
        file_name="a.pdf", file_path="C:/a.pdf", requirement="打印", intent=intent, quote=quote,
    )
    db.set_status(order_no, ORDER_FAILED)

    found = db.find_failed_order("C:/a.pdf", "打印")
    assert found is not None and found["order_no"] == order_no
    assert db.find_failed_order("C:/a.pdf", "其他需求") is None

    new_quote = calc_quote(4, 2, "color", "double")
    db.reopen_order(order_no, new_quote)
    row = db.get_order(order_no)
    assert row["status"] == "pending_confirm"
    assert row["pages"] == 4 and row["copies"] == 2
    assert row["total_price"] == new_quote.total_price
    db.close()


def test_pipeline_retry_reuses_failed_order(tmp_path):
    """同文件同需求第一次失败、第二次成功时，应复用同一订单号而不是重复建单。"""
    target = tmp_path / "合同_1份_黑白_单面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    cfg = default_config(db_path=db_path)

    first_engine = FakeEngine(tmp_path, pages=2, status="failed", mode=None)
    first = process_file(target, cfg, first_engine, db, orders_db=orders)
    assert first.status == "failed"
    assert first.retryable is True
    assert orders.get_order(first.order_no)["status"] == ORDER_FAILED

    second_engine = FakeEngine(tmp_path, pages=2, status="success", mode="B")
    second = process_file(target, cfg, second_engine, db, orders_db=orders)
    assert second.status == "success"
    assert second.order_no == first.order_no
    rows = orders.list_orders(limit=10)
    assert len(rows) == 1
    assert rows[0]["status"] == ORDER_PRINTED

    conn = sqlite3.connect(db_path)
    logs = conn.execute("SELECT status, order_no FROM print_logs ORDER BY id").fetchall()
    conn.close()
    assert len(logs) == 2
    assert {row[1] for row in logs} == {first.order_no}
    orders.close()
    db.close()


def test_pipeline_prepare_failure_is_non_retryable(tmp_path):
    """格式不支持等永久性错误应标记 retryable=False，且不创建订单。"""
    target = tmp_path / "未知文件_1份_黑白.xyz"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)

    class BadPrepareEngine(FakeEngine):
        def prepare_pdf(self, path):
            raise ValueError("不支持的未知格式: .xyz")

    result = process_file(
        target, default_config(db_path=db_path), BadPrepareEngine(tmp_path), db,
    )
    assert result.status == "failed"
    assert result.retryable is False
    assert result.order_no is None

    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    order_count = 0 if "orders" not in tables else conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    row = conn.execute("SELECT status FROM print_logs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert order_count == 0
    assert row[0] == "failed"
    db.close()


def test_pipeline_engine_failure_message_marks_non_retryable(tmp_path):
    target = tmp_path / "文档_1份_黑白_单面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)

    class CorruptEngine(FakeEngine):
        def execute(self, path, intent, prepared_pdf=None):
            return ProcessResult(status="failed", message="Office 转换失败: 文件损坏")

    result = process_file(
        target, default_config(db_path=db_path), CorruptEngine(tmp_path), db, orders_db=orders,
    )
    assert result.status == "failed"
    assert result.retryable is False
    assert orders.get_order(result.order_no)["status"] == ORDER_FAILED
    orders.close()
    db.close()


# 7. 本轮新增：确认框改参数 / 自定义价格 / 收款与搜索导出 / 迁移
def test_calc_quote_with_custom_price_table():
    prices = {
        ("mono", "single"): 1.0,
        ("mono", "double"): 1.5,
        ("color", "single"): 3.0,
        ("color", "double"): 5.0,
    }
    quote = calc_quote(pages=3, copies=2, color="color", sides="double", prices=prices)
    assert quote.sheets == 2
    assert quote.unit_price == 5.0
    assert quote.total_price == 20.0  # 5.0 × 2张 × 2份


def test_load_price_table_from_settings_file(tmp_path, monkeypatch):
    import settings

    fake_settings = tmp_path / "settings.json"
    fake_settings.write_text(
        '{"prices": {"mono_single": 1.0, "color_double": 4.5, "mono_double": "bad", "unknown": 9}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "SETTINGS_FILE", fake_settings)
    table = settings.load_price_table()
    assert table[("mono", "single")] == 1.0
    assert table[("color", "double")] == 4.5
    assert table[("mono", "double")] == settings.PRICE_PER_SHEET[("mono", "double")]
    assert table[("color", "single")] == settings.PRICE_PER_SHEET[("color", "single")]


def test_pipeline_confirm_overrides_reprices_order_and_engine_intent(tmp_path):
    target = tmp_path / "合同_1份_黑白_单面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    engine = FakeEngine(tmp_path, pages=3)
    seen = {}

    def confirm_with_edit(quote, order_no):
        seen["initial_total"] = quote.total_price
        return ConfirmDecision(True, "赵六", copies=4, color="color", sides="double")

    result = process_file(
        target, default_config(db_path=db_path), engine, db,
        confirm_callback=confirm_with_edit, orders_db=orders,
    )

    assert seen["initial_total"] == 1.5  # 黑白单面 0.5 × 3页 × 1份
    assert result.status == "success"
    assert result.intent.copies == 4
    assert result.intent.color == "color"
    assert result.intent.sides == "double"
    assert engine.executed_intent.copies == 4
    assert engine.executed_intent.color == "color"
    assert engine.executed_intent.sides == "double"
    assert result.quote.sheets == 2          # ceil(3/2)
    assert result.quote.total_price == 28.0  # 3.5 × 2张 × 4份

    order = orders.get_order(result.order_no)
    assert order["copies"] == 4
    assert order["color"] == "color"
    assert order["sides"] == "double"
    assert order["sheets"] == 2
    assert order["total_price"] == 28.0
    assert order["customer"] == "赵六"
    orders.close()
    db.close()


def test_orderdb_paid_search_summary_and_csv(tmp_path):
    db_path = tmp_path / "orders.db"
    db = OrderDB(db_path)
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    no1 = db.create_order(
        file_name="合同A.pdf", file_path="C:/a.pdf", requirement="打印",
        intent=intent, quote=calc_quote(2, 1, "mono", "single"),
    )
    no2 = db.create_order(
        file_name="海报B.png", file_path="C:/b.png", requirement="彩印",
        intent=intent, quote=calc_quote(2, 1, "color", "single"), customer="张三",
    )
    db.set_status(no1, ORDER_PRINTED)
    db.set_status(no2, ORDER_PRINTED)
    db.set_paid(no1, True)

    assert bool(db.get_order(no1)["paid"]) is True
    assert db.get_order(no1)["paid_at"]
    assert db.search_orders(keyword="张三")[0]["order_no"] == no2
    assert db.search_orders(keyword="合同A")[0]["order_no"] == no1
    assert db.search_orders(keyword="%") == []  # LIKE 通配符被转义

    summary = db.summarize()
    assert summary["total"] == 2
    assert summary["paid_amount"] == 1.0
    assert summary["unpaid_amount"] == 4.0

    csv_path = tmp_path / "orders.csv"
    count = export_orders_csv(db.search_orders(limit=10), csv_path)
    assert count == 2
    content = csv_path.read_text(encoding="utf-8-sig")
    assert "order_no" in content and no1 in content and no2 in content
    db.close()


def test_orderdb_migrates_paid_columns(tmp_path):
    db_path = tmp_path / "legacy_orders.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_no TEXT NOT NULL UNIQUE, customer TEXT NOT NULL DEFAULT '',
            file_name TEXT NOT NULL, file_path TEXT NOT NULL, requirement TEXT NOT NULL DEFAULT '',
            pages INTEGER NOT NULL DEFAULT 0, copies INTEGER NOT NULL DEFAULT 1,
            color TEXT NOT NULL DEFAULT 'mono', sides TEXT NOT NULL DEFAULT 'single',
            sheets INTEGER NOT NULL DEFAULT 0, unit_price REAL NOT NULL DEFAULT 0,
            total_price REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending_confirm',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

    db = OrderDB(db_path)
    cols = {row["name"] for row in db._conn.execute("PRAGMA table_info(orders)")}
    assert {"paid", "paid_at"} <= cols
    db.close()


# 8. 本轮新增：截图需求 / 指定打印机 / 重打 / 改价 / 数据维护
def test_pipeline_requirement_image_uses_vision_intent(tmp_path, monkeypatch):
    import watch_print

    target = tmp_path / "photo.jpg"
    target.write_bytes(b"fake-image")
    shot = tmp_path / "clip.png"
    shot.write_bytes(b"fake-shot")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    engine = FakeEngine(tmp_path, pages=2)
    seen = {}

    def fake_screenshot(image_path, config):
        seen["image"] = str(image_path)
        return watch_print.PrintIntent(
            need_print=True, copies=2, color="color", sides="double", inferred=True,
        )

    monkeypatch.setattr(watch_print, "analyze_screenshot_requirement", fake_screenshot)
    result = process_file(
        target, default_config(db_path=db_path), engine, db, requirement_image=str(shot),
    )
    db.close()

    assert seen["image"] == str(shot)
    assert result.status == "success"
    assert result.source == "screenshot_vision"
    assert result.intent.copies == 2 and result.intent.color == "color"
    assert result.quote.total_price == 7.0  # 3.5/张 × 1张 × 2份


def test_pipeline_screenshot_ollama_unavailable_defers(tmp_path, monkeypatch):
    import watch_print

    target = tmp_path / "photo.jpg"
    target.write_bytes(b"fake-image")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)

    def unavailable(*_args, **_kwargs):
        raise watch_print.OllamaUnavailableError("无法连接 Ollama")

    monkeypatch.setattr(watch_print, "analyze_screenshot_requirement", unavailable)
    result = process_file(
        target, default_config(db_path=db_path), engine=None, db=db,
        requirement_image=str(tmp_path / "clip.png"),
    )
    db.close()
    assert result.status == "failed"
    assert result.defer is True


def test_pipeline_confirm_printer_override_passed_to_engine(tmp_path):
    target = tmp_path / "文档_1份_黑白_单面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    engine = FakeEngine(tmp_path, pages=1)

    result = process_file(
        target, default_config(db_path=db_path), engine, db, orders_db=orders,
        confirm_callback=lambda quote, order_no: ConfirmDecision(True, "", printer="前台彩打"),
    )
    assert result.status == "success"
    assert engine.printer_passed == "前台彩打"
    orders.close()
    db.close()


def test_reprint_order_reuses_saved_params_and_logs(tmp_path):
    from pipeline import reprint_order

    target = tmp_path / "合同_1份_黑白_单面.pdf"
    target.write_bytes(b"fake")
    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    intent = PrintIntent(need_print=True, copies=2, color="color", sides="double")
    quote = calc_quote(3, 2, "color", "double")
    order_no = orders.create_order(
        file_name=target.name, file_path=str(target), requirement="彩印双面",
        intent=intent, quote=quote, customer="张三",
    )
    orders.set_status(order_no, ORDER_PICKED)

    engine = FakeEngine(tmp_path, pages=3, status="success", mode="B")
    result = reprint_order(order_no, default_config(db_path=db_path), engine, db, orders_db=orders)

    assert result.status == "success"
    assert result.source == "reprint"
    assert engine.executed is True
    assert engine.executed_intent.copies == 2
    assert engine.executed_intent.color == "color"
    assert engine.executed_intent.sides == "double"
    row = orders.get_order(order_no)
    assert row["status"] == ORDER_PRINTED
    assert row["customer"] == "张三"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    log = conn.execute("SELECT * FROM print_logs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert log["source"] == "reprint"
    assert log["order_no"] == order_no
    assert log["status"] == "success"
    orders.close()
    db.close()


def test_reprint_order_missing_file_fails(tmp_path):
    from pipeline import reprint_order

    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    orders = OrderDB(db_path)
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    order_no = orders.create_order(
        file_name="gone.pdf", file_path=str(tmp_path / "gone.pdf"), requirement="",
        intent=intent, quote=calc_quote(1, 1, "mono", "single"),
    )
    engine = FakeEngine(tmp_path, pages=1)
    result = reprint_order(order_no, default_config(db_path=db_path), engine, db, orders_db=orders)
    assert result.status == "failed"
    assert result.retryable is False
    assert engine.executed is False
    orders.close()
    db.close()


def test_orderdb_update_total_price_and_validation(tmp_path):
    db = OrderDB(tmp_path / "orders.db")
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    order_no = db.create_order(
        file_name="a.pdf", file_path="C:/a.pdf", requirement="",
        intent=intent, quote=calc_quote(2, 1, "mono", "single"),
    )
    db.update_total_price(order_no, 0.8)
    assert db.get_order(order_no)["total_price"] == 0.8
    with pytest.raises(ValueError):
        db.update_total_price(order_no, -1)
    with pytest.raises(ValueError):
        db.update_total_price(order_no, True)
    db.close()


def test_default_config_reads_extended_user_settings(tmp_path, monkeypatch):
    import settings

    fake_settings = tmp_path / "settings.json"
    fake_settings.write_text(
        '{"ollama_host": "http://192.168.1.9:11434/", "ollama_model": "qwen-test",'
        ' "ollama_vision_model": "vl-test", "ollama_timeout": 12, "ollama_retries": 2,'
        ' "stable_seconds": 0.3, "auto_confirm": true}',
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "SETTINGS_FILE", fake_settings)
    cfg = settings.default_config(db_path=tmp_path / "x.db")
    assert cfg.ollama_host == "http://192.168.1.9:11434"
    assert cfg.ollama_model == "qwen-test"
    assert cfg.ollama_vision_model == "vl-test"
    assert cfg.ollama_timeout == 12.0
    assert cfg.ollama_retries == 2
    assert cfg.stable_seconds == 0.3
    assert cfg.auto_confirm is True


def test_settings_frozen_project_dir_uses_exe_directory(tmp_path, monkeypatch):
    import settings

    exe_path = tmp_path / "AIPrintShop" / "AIPrintShop.exe"
    exe_path.parent.mkdir()
    monkeypatch.setattr(settings.sys, "frozen", True, raising=False)
    monkeypatch.setattr(settings.sys, "executable", str(exe_path))
    assert settings._resolve_project_dir() == exe_path.parent


def test_check_db_backup_prune_and_range(tmp_path, capsys):
    import check_db

    db_path = tmp_path / "app.db"
    db = PrintLogDB(db_path)
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    db.log(tmp_path / "old.pdf", intent=intent, source="filename", status="success")
    db.close()
    orders = OrderDB(db_path)
    old_no = orders.create_order(
        file_name="old.pdf", file_path="C:/old.pdf", requirement="",
        intent=intent, quote=calc_quote(1, 1, "mono", "single"),
    )
    orders.set_status(old_no, ORDER_PICKED)
    keep_no = orders.create_order(
        file_name="keep.pdf", file_path="C:/keep.pdf", requirement="",
        intent=intent, quote=calc_quote(1, 1, "mono", "single"),
    )
    orders.set_status(keep_no, ORDER_PRINTED)
    orders.close()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("UPDATE print_logs SET created_at = '2020-01-01T10:00:00+08:00'")
    conn.execute("UPDATE orders SET created_at = '2020-01-01T10:00:00+08:00' WHERE order_no = ?", (old_no,))
    conn.commit()

    assert check_db.prune_logs(conn, 30) == 1
    assert check_db.prune_orders(conn, 30) == 1
    remaining = [row[0] for row in conn.execute("SELECT order_no FROM orders")]
    assert remaining == [keep_no]

    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    check_db.print_range(conn, today, today)
    out = capsys.readouterr().out
    assert "区间报表" in out and "1 单" in out

    backup = check_db.backup_database(conn, tmp_path / "backups" / "snap.db")
    conn.close()
    assert backup.exists()
    snap = sqlite3.connect(backup)
    assert snap.execute("SELECT order_no FROM orders").fetchone()[0] == keep_no
    snap.close()
