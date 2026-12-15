"""生成桌面应用图标 assets/app.ico（多尺寸）。运行：python tools/make_icon.py"""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "app.ico"


def draw_icon(size: int = 256) -> Image.Image:
    scale = size / 256

    def s(value: float) -> int:
        return int(round(value * scale))

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 深色圆角底板
    d.rounded_rectangle([s(8), s(8), s(248), s(248)], radius=s(52), fill=(31, 36, 48, 255))
    # 顶部纸张
    d.rounded_rectangle([s(72), s(34), s(184), s(104)], radius=s(12), fill=(240, 244, 250, 255))
    # 打印机机身
    d.rounded_rectangle([s(40), s(88), s(216), s(176)], radius=s(20), fill=(226, 232, 240, 255))
    # 出纸槽
    d.rounded_rectangle([s(66), s(112), s(190), s(124)], radius=s(6), fill=(31, 36, 48, 255))
    # 下方打印出的纸张
    d.rounded_rectangle([s(78), s(150), s(178), s(228)], radius=s(10), fill=(255, 255, 255, 255))
    # 纸上的文字线
    for i, y in enumerate((176, 192, 208)):
        width = 72 if i < 2 else 44
        d.rounded_rectangle([s(96), s(y), s(96 + width), s(y + 8)], radius=s(4), fill=(148, 163, 184, 255))
    # 机身状态灯与顶部绿点
    d.ellipse([s(188), s(132), s(208), s(152)], fill=(34, 197, 94, 255))
    d.ellipse([s(46), s(46), s(62), s(62)], fill=(34, 197, 94, 255))
    return img


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    base = draw_icon(256)
    base.save(OUT, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    print(f"已生成图标: {OUT}")


if __name__ == "__main__":
    main()
