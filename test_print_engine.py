import sys
from pathlib import Path

import pytest
from PIL import Image

pytest.importorskip("win32print")
from print_engine import PrintEngine

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="打印引擎依赖 Windows API")


@pytest.fixture()
def engine():
    return PrintEngine()


def test_img_to_pdf_creates_valid_pdf(engine, tmp_path):
    img_path = tmp_path / "sample.png"
    out_pdf = tmp_path / "sample.pdf"
    Image.new("RGB", (32, 32), color=(200, 50, 50)).save(img_path)

    engine._img_to_pdf(str(img_path), str(out_pdf))

    assert out_pdf.exists()
    assert out_pdf.read_bytes().startswith(b"%PDF")


def test_virtual_printer_filter(engine):
    assert engine._is_virtual_printer("Microsoft Print to PDF") is True
    assert engine._is_virtual_printer("OneNote") is True
    assert engine._is_virtual_printer("HP LaserJet M1005") is False


def test_preferred_printer_has_priority():
    engine = PrintEngine(preferred_printer="测试打印机")
    assert engine._probe_physical_printer() == "测试打印机"

    engine.set_preferred_printer(None)
    engine.set_preferred_printer("测试打印机")
    assert engine.preferred_printer == "测试打印机"


def test_unsupported_suffix_returns_failed(engine, tmp_path):
    bad = tmp_path / "unexpected.xyz"
    bad.write_text("hello", encoding="utf-8")

    result = engine.execute(str(bad))

    assert result.status == "failed"
    assert "不支持" in result.message


def test_execute_degrades_to_desktop_without_printer(engine, tmp_path, monkeypatch):
    """无实体打印机时，图片应走模式 A 存桌面并返回 saved。"""
    monkeypatch.setattr(engine, "_probe_physical_printer", lambda: None)
    monkeypatch.setattr(engine, "desktop_path", tmp_path)
    monkeypatch.setattr(engine, "sumatra_path", None)
    img_path = tmp_path / "photo.png"
    Image.new("RGB", (16, 16), color=(0, 128, 255)).save(img_path)

    result = engine.execute(str(img_path))

    assert result.status == "saved"
    assert result.mode == "A"
    assert result.output_path and Path(result.output_path).exists()
    assert Path(result.output_path).read_bytes().startswith(b"%PDF")


def test_text_to_pdf_creates_valid_pdf(engine, tmp_path):
    txt = tmp_path / "note.txt"
    txt.write_text("第一行中文内容\nSecond line 123\n" * 10, encoding="utf-8")
    out_pdf = tmp_path / "note.pdf"

    engine._text_to_pdf(str(txt), str(out_pdf))

    assert out_pdf.exists() and out_pdf.read_bytes().startswith(b"%PDF")
    from pypdf import PdfReader
    assert len(PdfReader(str(out_pdf)).pages) >= 1


def test_tiff_and_gif_images_supported(engine, tmp_path):
    for ext in ("tiff", "gif"):
        img_path = tmp_path / f"pic.{ext}"
        Image.new("RGB", (20, 20), color=(10, 20, 30)).save(img_path)
        out_pdf = tmp_path / f"pic_{ext}.pdf"
        engine._img_to_pdf(str(img_path), str(out_pdf))
        assert out_pdf.read_bytes().startswith(b"%PDF")
