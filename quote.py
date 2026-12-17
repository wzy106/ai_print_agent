"""打印报价与预览：统计页数、计算价格、生成首页缩略图。"""
from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image
from pypdf import PdfReader

from settings import IMAGE_SUFFIXES, PRICE_PER_SHEET

log = logging.getLogger("quote")


@dataclass(frozen=True)
class Quote:
    """一次打印任务的报价信息（按当前打印意图计算）。"""
    pages: int
    copies: int
    color: str
    sides: str
    sheets: int          # 每份用纸张数（双面 = ceil(pages / 2)）
    unit_price: float    # 每张纸单价（元）
    total_price: float   # 总价（元）
    thumbnail_path: str | None = None


def count_pdf_pages(pdf_path: str | Path) -> int:
    """读取 PDF 页数；失败时按 1 页保守估算。"""
    try:
        reader = PdfReader(str(pdf_path))
        return max(1, len(reader.pages))
    except Exception as exc:
        log.warning("读取 PDF 页数失败（按 1 页计）：%s | %s", pdf_path, exc)
        return 1


def price_per_sheet(color: str, sides: str, prices: dict | None = None) -> float:
    table = prices or PRICE_PER_SHEET
    return table.get((color, sides), table.get(("mono", "single"), PRICE_PER_SHEET[("mono", "single")]))


def calc_quote(pages: int, copies: int, color: str, sides: str, prices: dict | None = None) -> Quote:
    """按页数/份数/颜色/单双面计算报价；prices 可传入自定义报价表（默认 settings 价格表）。"""
    pages = max(1, int(pages))
    copies = max(1, int(copies))
    sheets = math.ceil(pages / 2) if sides == "double" else pages
    unit = price_per_sheet(color, sides, prices)
    total = round(unit * sheets * copies, 2)
    return Quote(
        pages=pages, copies=copies, color=color, sides=sides,
        sheets=sheets, unit_price=unit, total_price=total,
    )


def make_thumbnail(source_path: str | Path, pdf_path: str | Path, temp_dir: str | Path, max_size: int = 240) -> str | None:
    """生成首页缩略图：图片用 Pillow，PDF/Office（已转 PDF）用 pypdfium2 渲染第一页。"""
    out_path = Path(temp_dir) / f"thumb_{uuid.uuid4().hex[:8]}.png"
    try:
        if Path(source_path).suffix.lower() in IMAGE_SUFFIXES:
            with Image.open(source_path) as img:
                img.thumbnail((max_size, max_size))
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGB")
                img.save(out_path, "PNG")
            return str(out_path)

        try:
            import pypdfium2 as pdfium
        except ImportError:
            return None
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            page = pdf[0]
            bitmap = page.render(scale=1.5)
            pil = bitmap.to_pil()
            pil.thumbnail((max_size, max_size))
            pil.save(out_path, "PNG")
        finally:
            pdf.close()
        return str(out_path)
    except Exception as exc:
        log.warning("生成缩略图失败：%s", exc)
        try:
            if out_path.exists():
                out_path.unlink()
        except OSError:
            pass
        return None


def build_quote(
    source_path: str | Path, intent: Any, pdf_path: str | Path,
    temp_dir: str | Path, make_preview: bool = False, prices: dict | None = None,
) -> Quote:
    """基于统一转换后的 PDF 计算报价，可选生成首页缩略图。"""
    pages = count_pdf_pages(pdf_path)
    base = calc_quote(pages, intent.copies, intent.color, intent.sides, prices=prices)
    if not make_preview:
        return base
    thumb = make_thumbnail(source_path, pdf_path, temp_dir)
    return Quote(
        pages=base.pages, copies=base.copies, color=base.color, sides=base.sides,
        sheets=base.sheets, unit_price=base.unit_price, total_price=base.total_price,
        thumbnail_path=thumb,
    )
