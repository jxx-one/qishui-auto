# -*- coding: utf-8 -*-
"""把 icon_src.png 切成多尺寸 Windows ico，供 PyInstaller --icon 使用。"""
from pathlib import Path
from PIL import Image

HERE = Path(__file__).resolve().parent
SRC = HERE / "icon_src.png"
OUT = HERE / "qishui-auto.ico"

SIZES = [16, 24, 32, 48, 64, 128, 256]

im = Image.open(SRC).convert("RGBA")
# 等比缩放到正方形内，居中，保持圆角图标不被拉伸
side = min(im.size)
left = (im.width - side) // 2
top = (im.height - side) // 2
im = im.crop((left, top, left + side, top + side))

icons = [im.resize((s, s), Image.LANCZOS) for s in SIZES]
# ICO 直接用 256 大图 + sizes 列表，PIL 会在内部生成各尺寸
icons[-1].save(OUT, format="ICO", sizes=[(s, s) for s in SIZES])
print(f"saved {OUT} sizes={SIZES}")
