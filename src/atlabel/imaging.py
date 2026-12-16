from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from .contracts import ResolvedObject

JPEG_MIME = "image/jpeg"
PREVIEW_COLORS = {0: (255, 70, 70), 1: (70, 170, 255), 2: (215, 215, 215)}


@dataclass
class RenderedImage:
    data: bytes
    width: int
    height: int
    mime: str = JPEG_MIME


def region_px_to_norm(px: Sequence[int], width: int, height: int) -> list[float]:
    return [px[0] / width, px[1] / height, px[2] / width, px[3] / height]


def region_norm_to_px(region: Sequence[float], width: int, height: int) -> list[int]:
    x0 = min(max(int(round(region[0] * width)), 0), width)
    y0 = min(max(int(round(region[1] * height)), 0), height)
    x1 = min(max(int(round(region[2] * width)), 0), width)
    y1 = min(max(int(round(region[3] * height)), 0), height)
    if x1 <= x0:
        x0 = min(x0, width - 1)
        x1 = x0 + 1
    if y1 <= y0:
        y0 = min(y0, height - 1)
        y1 = y0 + 1
    return [x0, y0, x1, y1]


def output_size(region_w: int, region_h: int, max_side: int) -> tuple[int, int]:
    if region_w >= region_h:
        return max_side, max(1, int(round(region_h * max_side / region_w)))
    return max(1, int(round(region_w * max_side / region_h))), max_side


def open_canonical(path: str | Path) -> Image.Image:
    with Image.open(path) as im:
        im.load()
        return im.convert("RGB")


def _load_font(size: int) -> ImageFont.ImageFont:
    for name in ("arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _draw_grid(img: Image.Image, divisions: int = 10) -> Image.Image:
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size
    line_color = (255, 255, 0, 110)
    for i in range(1, divisions):
        x = int(round(w * i / divisions))
        y = int(round(h * i / divisions))
        draw.line([(x, 0), (x, h)], fill=line_color, width=1)
        draw.line([(0, y), (w, y)], fill=line_color, width=1)
    font = _load_font(max(10, min(16, min(w, h) // 40)))
    for i in range(1, divisions):
        label = f"{i / divisions:.1f}"
        x = int(round(w * i / divisions))
        y = int(round(h * i / divisions))
        draw.text((x + 2, 2), label, fill=(255, 255, 0, 230), font=font)
        draw.text((2, y + 2), label, fill=(255, 255, 0, 230), font=font)
    return Image.alpha_composite(base, overlay).convert("RGB")


def render_region(img: Image.Image, px_box: Sequence[int], max_side: int, grid: bool = False) -> RenderedImage:
    x0, y0, x1, y1 = [int(v) for v in px_box]
    crop = img.crop((x0, y0, x1, y1))
    out_w, out_h = output_size(x1 - x0, y1 - y0, max_side)
    if (out_w, out_h) == crop.size:
        out = crop.copy()
    else:
        out = crop.resize((out_w, out_h), Image.Resampling.LANCZOS)
    if grid:
        out = _draw_grid(out)
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=92, optimize=False)
    return RenderedImage(data=buf.getvalue(), width=out_w, height=out_h)


def _badge(draw: ImageDraw.ImageDraw, x: float, y: float, text: str, font, fg: tuple[int, int, int]) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    tw, th = right - left, bottom - top
    pad = 3
    draw.rounded_rectangle([x - pad, y - pad, x + tw + pad, y + th + pad], radius=3, fill=(0, 0, 0, 175))
    draw.text((x - left, y - top), text, fill=fg + (255,), font=font)
    return tw + pad * 2, th + pad * 2


def render_preview(img: Image.Image, objects: Sequence[ResolvedObject], max_side: int, width: int, height: int) -> RenderedImage:
    out_w, out_h = output_size(width, height, max_side)
    base = img.copy() if (out_w, out_h) == (width, height) else img.resize((out_w, out_h), Image.Resampling.LANCZOS)
    base = base.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    long_out = max(out_w, out_h)
    lw = max(2, round(long_out / 640))
    radius = max(4, lw + 3)
    font_obj = _load_font(max(13, long_out // 60))
    font_corner = _load_font(max(11, long_out // 90))

    if not objects:
        _badge(draw, 8, 8, "no objects (0)", font_obj, (255, 255, 255))

    for i, obj in enumerate(objects):
        color = PREVIEW_COLORS.get(obj.color_id, (255, 255, 255))
        pts = [(c.x * out_w, c.y * out_h) for c in obj.corners]
        x0, y0, x1, y1 = obj.bbox[0] * out_w, obj.bbox[1] * out_h, obj.bbox[2] * out_w, obj.bbox[3] * out_h
        # 先画深色衬线，再画彩色细线，避免遮挡装甲板主体
        draw.rectangle([x0, y0, x1, y1], outline=(0, 0, 0, 160), width=lw + 2)
        draw.rectangle([x0, y0, x1, y1], outline=color + (230,), width=lw)
        draw.line(pts + [pts[0]], fill=(0, 0, 0, 160), width=lw + 2, joint="curve")
        draw.line(pts + [pts[0]], fill=color + (255,), width=lw, joint="curve")
        for name, c, pt in zip(("LT", "LB", "RB", "RT"), obj.corners, pts):
            if c.v >= 2:
                draw.ellipse([pt[0] - radius - 1, pt[1] - radius - 1, pt[0] + radius + 1, pt[1] + radius + 1], fill=(0, 0, 0, 220))
                draw.ellipse([pt[0] - radius, pt[1] - radius, pt[0] + radius, pt[1] + radius], fill=color + (255,))
            else:
                draw.ellipse([pt[0] - radius, pt[1] - radius, pt[0] + radius, pt[1] + radius], fill=(0, 0, 0, 120), outline=color + (255,), width=max(2, lw))
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            tx = pt[0] + (radius + 5 if pt[0] >= cx else -(radius + 5)) - (0 if pt[0] >= cx else 24)
            ty = pt[1] + (radius + 4 if pt[1] >= cy else -(radius + 20))
            tx = min(max(tx, 2), out_w - 28)
            ty = min(max(ty, 2), out_h - 18)
            _badge(draw, tx, ty, name, font_corner, color)
        label = f"#{i + 1} {obj.label_ascii}"
        text = label
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font_obj)
        lx = min(max(x0, 2), max(2, out_w - (right - left) - 10))
        ly = y0 - (bottom - top) - 12
        if ly < 2:
            ly = min(max(y1 + 6, 2), out_h - (bottom - top) - 10)
        _badge(draw, lx, ly, text, font_obj, color)
    out = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=92, optimize=False)
    return RenderedImage(data=buf.getvalue(), width=out_w, height=out_h)
