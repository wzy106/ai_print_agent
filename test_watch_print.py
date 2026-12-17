import sqlite3
from pathlib import Path

import pytest
from watch_print import (
    parse_filename_intent, validate_intent, extract_json_object, _parse_cn_number,
    PrintLogDB, PrintIntent,
)


def _write_pdf(path: Path, pages: int = 1) -> Path:
    from pypdf import PdfWriter
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    with open(path, "wb") as f:
        writer.write(f)
    return path


# 1. 测试文件名正则解析 (Unit Test)
def test_parse_filename_intent_basic():
    """测试：普通文件名带明确参数，能不能准确抓出来"""
    intent = parse_filename_intent("测试文档_3份_彩印_双面.pdf")
    assert intent is not None
    assert intent.copies == 3
    assert intent.color == "color"
    assert intent.sides == "double"


def test_parse_filename_intent_no_keyword():
    """测试：文件名没关键词，应该返回 None"""
    intent = parse_filename_intent("普通风景照.jpg")
    assert intent is None


def test_parse_filename_intent_ignore():
    """测试：文件名包含‘不打印’"""
    intent = parse_filename_intent("机密文件_不打印.docx")
    assert intent is not None
    assert intent.need_print is False


# 2. 测试模型返回的 JSON 提取与严格校验 (Unit Test)
def test_extract_json_object():
    """测试：模型像往常一样输出了代码块包裹的 JSON，能不能把它剥离出来"""
    # 用字符串乘法动态生成三个反引号，防止 Markdown 渲染器截断代码
    bt = "`" * 3
    raw_model_output = f"""
    好的，我已经理解了您的需求：
    {bt}json
    {{"need_print": true, "copies": 2, "color": "color", "sides": "double"}}
    {bt}
    """
    data = extract_json_object(raw_model_output)
    assert data is not None
    assert data["copies"] == 2


def test_validate_intent_success():
    """测试：正常的参数，能不能通过校验"""
    data = {"need_print": True, "copies": 1, "color": "mono", "sides": "single"}
    intent = validate_intent(data)
    assert intent.copies == 1
    assert intent.color == "mono"


def test_validate_intent_fail_out_of_range():
    """测试：模型发疯输出了 999份，能不能被拦住并抛出异常"""
    data = {"need_print": True, "copies": 999, "color": "mono", "sides": "single"}
    with pytest.raises(ValueError, match="copies 超出范围"):
        validate_intent(data)


def test_validate_intent_fail_wrong_type():
    """测试：模型输出了 copies='三份'，类型错误，能不能被拦住"""
    data = {"need_print": True, "copies": "三份", "color": "mono", "sides": "single"}
    with pytest.raises(ValueError, match="非法 copies"):
        validate_intent(data)


# 3. 中文数字解析边界（回归测试：曾经把“一百”错误解析为 10）
def test_parse_cn_number_hundred():
    assert _parse_cn_number("一百") == 100
    assert _parse_cn_number("两百") == 200
    assert _parse_cn_number("百") == 100
    assert _parse_cn_number("一百零五") == 105
    assert _parse_cn_number("一百二十") == 120


def test_parse_cn_number_tens():
    assert _parse_cn_number("十") == 10
    assert _parse_cn_number("十二") == 12
    assert _parse_cn_number("二十") == 20
    assert _parse_cn_number("三十五") == 35


def test_parse_filename_intent_cn_hundred():
    """文件名写“一百份”应解析为 100 份（上限截断）"""
    intent = parse_filename_intent("报告_一百份.pdf")
    assert intent is not None
    assert intent.copies == 100


# 4. 数据库迁移与共享 pipeline 回归测试（P1）
def test_printlogdb_migrates_legacy_schema(tmp_path):
    """旧库没有 mode/output_path/duration_ms 列时，初始化应自动补齐并可写入。"""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE print_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, file_name TEXT NOT NULL, file_path TEXT NOT NULL,
            file_size INTEGER, suffix TEXT, need_print INTEGER NOT NULL, copies INTEGER,
            color TEXT, sides TEXT, inferred INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL,
            status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

    db = PrintLogDB(db_path)
    intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
    db.log(Path("x.pdf"), intent=intent, source="filename", status="saved", mode="A", duration_ms=42)
    db.close()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(print_logs)")}
    row = conn.execute("SELECT * FROM print_logs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert {"mode", "output_path", "duration_ms"} <= columns
    assert row["mode"] == "A"
    assert row["duration_ms"] == 42


def test_process_file_records_mode_and_duration(tmp_path):
    """共享 pipeline 应完成报价、生成订单并写入 print_logs。"""
    from pipeline import ProcessResult, process_file
    from settings import default_config

    class FakeEngine:
        def __init__(self):
            self.prepared = _write_pdf(tmp_path / "prepared.pdf", pages=3)
            self.executed = False

        def prepare_pdf(self, path):
            return str(self.prepared)

        def execute(self, path, intent, prepared_pdf=None):
            assert intent.copies == 2
            assert intent.color == "color"
            assert intent.sides == "double"
            assert prepared_pdf is not None
            self.executed = True
            return ProcessResult(status="saved", mode="A", output_path=str(tmp_path / "out.pdf"), message="已保存到桌面")

    target = tmp_path / "合同_2份_彩印_双面.pdf"
    target.write_bytes(b"%PDF-1.4 test")
    db_path = tmp_path / "print_logs.db"
    db = PrintLogDB(db_path)
    engine = FakeEngine()
    result = process_file(target, default_config(db_path=db_path), engine, db)
    assert result.status == "saved"
    assert result.mode == "A"
    assert result.output_path == str(tmp_path / "out.pdf")
    assert engine.executed is True
    assert result.quote is not None and result.quote.pages == 3
    assert result.quote.total_price == 14.0  # 彩印双面 3.5/张 × 2张 × 2份
    assert result.order_no and result.order_no.endswith("-001")
    assert not engine.prepared.exists()  # 预转换 PDF 已清理
    db.close()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM print_logs ORDER BY id DESC LIMIT 1").fetchone()
    order = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row["status"] == "saved"
    assert row["mode"] == "A"
    assert row["output_path"] == str(tmp_path / "out.pdf")
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert row["order_no"] == result.order_no
    assert order["status"] == "printed"
    assert order["total_price"] == 14.0


# 5. FileTracker / 并发写库 / P2 行为回归测试
def test_file_tracker_backoff_and_circuit_breaker(tmp_path):
    from watch_print import FileTracker, MAX_FAIL_RETRIES, fingerprint_of

    f = tmp_path / "a.pdf"
    f.write_bytes(b"content")
    key = str(f)
    tracker = FileTracker(ttl=60.0, max_entries=10)

    delays = [tracker.release_for_retry(key) for _ in range(MAX_FAIL_RETRIES)]

    assert delays[:4] == [2.0, 4.0, 8.0, 16.0]
    assert delays[-1] == -1.0  # 达到上限触发熔断
    # 熔断后该指纹被标记为已处理，不再重复抢占
    assert tracker.try_claim(key, fingerprint_of(f)) is False


def test_file_tracker_dedup_by_fingerprint(tmp_path):
    from watch_print import FileTracker, fingerprint_of

    f = tmp_path / "b.pdf"
    f.write_bytes(b"1")
    key = str(f)
    tracker = FileTracker(ttl=60.0, max_entries=10)
    fp1 = fingerprint_of(f)

    assert tracker.try_claim(key, fp1) is True
    tracker.complete(key, fp1)
    assert tracker.try_claim(key, fp1) is False  # 同指纹去重

    f.write_bytes(b"2 changed content")
    fp2 = fingerprint_of(f)
    assert fp2 != fp1
    assert tracker.try_claim(key, fp2) is True    # 文件变化后允许重新处理


def test_printlogdb_concurrent_writes(tmp_path):
    import threading

    db_path = tmp_path / "concurrent.db"
    PrintLogDB(db_path).close()
    errors = []

    def worker(idx: int):
        try:
            db = PrintLogDB(db_path)
            intent = PrintIntent(need_print=True, copies=1, color="mono", sides="single")
            for j in range(10):
                db.log(Path(f"{idx}_{j}.pdf"), intent=intent, source="filename",
                       status="success", mode="B", duration_ms=j)
            db.close()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM print_logs").fetchone()[0]
    conn.close()
    assert count == 40


def test_pipeline_clipboard_text_falls_back_to_llm(tmp_path, monkeypatch):
    import watch_print
    from pipeline import process_file
    from print_engine import ProcessResult
    from settings import default_config

    calls = {}

    def fake_analyze(requirement_text, filename, config):
        calls["text"] = requirement_text
        calls["filename"] = filename
        return watch_print.PrintIntent(
            need_print=True, copies=3, color="mono", sides="single", inferred=True,
        )

    monkeypatch.setattr(watch_print, "analyze_requirement_intent", fake_analyze)

    class FakeEngine:
        def __init__(self):
            self.prepared = _write_pdf(tmp_path / "prepared.pdf", pages=1)
            self.executed_intent = None

        def prepare_pdf(self, path):
            return str(self.prepared)

        def execute(self, path, intent, prepared_pdf=None):
            self.executed_intent = intent
            return ProcessResult(status="success", mode="B", message="ok")

    target = tmp_path / "photo.jpg"
    target.write_bytes(b"fake-image")
    db_path = tmp_path / "logs.db"
    db = PrintLogDB(db_path)
    engine = FakeEngine()
    result = process_file(
        target, default_config(db_path=db_path), engine, db,
        requirement_text="弄三张出来",
    )
    db.close()

    assert result.status == "success"
    assert result.source == "clipboard_ollama"
    assert calls == {"text": "弄三张出来", "filename": "photo.jpg"}
    assert engine.executed_intent is not None and engine.executed_intent.copies == 3


def test_suffix_whitelist_single_source():
    """格式白名单应由 settings 统一提供，watch_print / quote 不再各自维护副本。"""
    import quote as quote_module
    import settings
    import watch_print as wp

    assert wp.IMAGE_SUFFIXES is settings.IMAGE_SUFFIXES
    assert quote_module.IMAGE_SUFFIXES is settings.IMAGE_SUFFIXES
    assert wp.TEXT_PREVIEW_SUFFIXES is settings.TEXT_SUFFIXES
    assert {".gif", ".tiff", ".txt"} <= settings.SUPPORTED_SUFFIXES


def test_watch_service_non_retryable_failure_goes_dead(tmp_path):
    """不可重试失败应直接熔断记为 dead，且同指纹不再被抢占。"""
    from pipeline import ProcessResult
    from settings import default_config
    from watch_print import WatchService, fingerprint_of, normalize_path

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    target = watch_dir / "合同_1份_黑白.pdf"
    target.write_bytes(b"fake")
    prepared = _write_pdf(tmp_path / "prepared.pdf", pages=1)

    class PermanentFailEngine:
        def prepare_pdf(self, path):
            return str(prepared)

        def execute(self, path, intent, prepared_pdf=None):
            return ProcessResult(status="failed", message="不支持的未知格式: .pdf", retryable=False)

    cfg = default_config(watch_dir=watch_dir, db_path=tmp_path / "app.db", stable_seconds=0.2)
    service = WatchService(cfg)
    service.print_engine = PermanentFailEngine()
    key = normalize_path(target)
    fp = fingerprint_of(target)
    assert service.tracker.try_claim(key, fp) is True

    service._handle_claimed(key, target)

    conn = sqlite3.connect(tmp_path / "app.db")
    rows = conn.execute("SELECT status, error FROM print_logs ORDER BY id").fetchall()
    conn.close()
    assert any(status == "dead" and "non-retryable" in (error or "") for status, error in rows)
    # 熔断后同指纹不再允许重新抢占（不进入重试循环）
    assert service.tracker.try_claim(key, fp) is False
    service.close()


# 6. 本轮新增：Ollama 不可用不消耗文件重试计数
def test_file_tracker_defer_retry_does_not_consume_fail_count(tmp_path):
    from watch_print import FileTracker

    f = tmp_path / "a.pdf"
    f.write_bytes(b"content")
    key = str(f)
    tracker = FileTracker(ttl=60.0, max_entries=10)

    for _ in range(15):
        tracker.defer_retry(key, delay=0.1)
    assert tracker.fail_count(key) == 0
    # 之后真正的失败仍从第 1 次开始退避，而不是已熔断
    assert tracker.release_for_retry(key) == 2.0


def test_pipeline_ollama_unavailable_returns_defer(tmp_path, monkeypatch):
    import watch_print
    from pipeline import process_file
    from settings import default_config

    def unavailable(*_args, **_kwargs):
        raise watch_print.OllamaUnavailableError("无法连接 Ollama: Connection refused")

    monkeypatch.setattr(watch_print, "analyze_print_intent", unavailable)

    target = tmp_path / "photo.jpg"
    target.write_bytes(b"fake-image")
    db_path = tmp_path / "logs.db"
    db = PrintLogDB(db_path)
    result = process_file(target, default_config(db_path=db_path), engine=None, db=db)
    db.close()

    assert result.status == "failed"
    assert result.defer is True
    assert result.retryable is True
    assert "Ollama 不可用" in result.message


def test_watch_service_defer_does_not_consume_retry_budget(tmp_path, monkeypatch):
    import watch_print
    from pipeline import ProcessResult
    from settings import default_config
    from watch_print import WatchService, fingerprint_of, normalize_path

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    target = watch_dir / "photo.jpg"
    target.write_bytes(b"fake")

    def fake_process_file(*_args, **_kwargs):
        return ProcessResult(status="failed", message="Ollama 不可用", defer=True)

    monkeypatch.setattr(watch_print, "process_file", fake_process_file)

    cfg = default_config(watch_dir=watch_dir, db_path=tmp_path / "app.db", stable_seconds=0.05)
    service = WatchService(cfg)
    service.print_engine = object()
    key = normalize_path(target)
    fp = fingerprint_of(target)
    assert service.tracker.try_claim(key, fp) is True

    service._handle_claimed(key, target)

    assert service.tracker.fail_count(key) == 0
    # 处于短冷却期，避免立即空转，但不会被熔断
    assert service.tracker.try_claim(key, fp) is False
    service.close()


# 7. 本轮新增：defer 指数退避与剪贴板截图需求解析
def test_file_tracker_defer_retry_exponential_backoff(tmp_path):
    from watch_print import FileTracker, OLLAMA_DEFER_DELAY, OLLAMA_DEFER_CAP

    f = tmp_path / "a.pdf"
    f.write_bytes(b"content")
    key = str(f)
    tracker = FileTracker(ttl=60.0, max_entries=10)

    delays = [tracker.defer_retry(key) for _ in range(6)]
    assert delays[0] == OLLAMA_DEFER_DELAY
    assert delays[:4] == [5.0, 10.0, 20.0, 40.0]
    assert delays[4] == OLLAMA_DEFER_CAP and delays[5] == OLLAMA_DEFER_CAP
    assert tracker.fail_count(key) == 0


def test_analyze_screenshot_requirement_parses_vision_json(tmp_path, monkeypatch):
    import watch_print
    from settings import default_config

    shot = tmp_path / "clip.png"
    shot.write_bytes(b"fake-image-bytes")
    captured = {}

    def fake_request(host, method, path, payload, timeout):
        captured["model"] = payload["model"]
        captured["has_image"] = bool(payload.get("images"))
        return {"response": '{"need_print": true, "copies": 3, "color": "color", "sides": "double"}'}

    monkeypatch.setattr(watch_print, "_ollama_request", fake_request)
    intent = watch_print.analyze_screenshot_requirement(shot, default_config())

    assert intent is not None
    assert intent.need_print is True
    assert intent.copies == 3 and intent.color == "color" and intent.sides == "double"
    assert intent.inferred is True
    assert captured["has_image"] is True
    assert captured["model"] == default_config().ollama_vision_model


def test_analyze_screenshot_requirement_raises_when_ollama_unavailable(tmp_path, monkeypatch):
    import watch_print
    from settings import default_config

    shot = tmp_path / "clip.png"
    shot.write_bytes(b"fake-image-bytes")

    def boom(*_args, **_kwargs):
        raise watch_print.OllamaUnavailableError("无法连接 Ollama: refused")

    monkeypatch.setattr(watch_print, "_ollama_request", boom)
    with pytest.raises(watch_print.OllamaUnavailableError):
        watch_print.analyze_screenshot_requirement(shot, default_config())