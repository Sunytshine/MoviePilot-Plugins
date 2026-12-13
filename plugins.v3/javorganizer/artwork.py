"""Artwork downloader, smart poster cropper, and 6-style Chinese badge watermark renderer."""
from __future__ import annotations

import base64
import os
from io import BytesIO
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ASSETS_FONT = ASSETS_DIR / "font.ttf"
CUSTOM_FONT_DIRS = [
    Path("/config/plugins/JavOrganizer/fonts"),
    Path("/config/plugins/JavOrganizer"),
]
ALLOWED_FONT_EXTS = {".ttf", ".otf", ".ttc"}

WATERMARK_FONTS = [
    {"id": "pmzd", "title": "庞门正道标题体（默认 · 粗黑醒目）", "path": str(ASSETS_DIR / "font.ttf")},
    {"id": "chaohei", "title": "超黑体（厚重饱满）", "path": str(ASSETS_DIR / "chaohei.ttf")},
    {"id": "yasong", "title": "雅宋体（典雅复古）", "path": str(ASSETS_DIR / "yasong.ttf")},
    {"id": "wqy", "title": "文泉驿正黑（标准无衬线）", "path": "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"},
    {"id": "jp_gothic", "title": "日系哥特黑体（简洁现代）", "path": "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf"},
    {"id": "custom", "title": "自定义字体（读取右侧字体路径）", "path": ""},
]
FONT_PATH_MAP: Dict[str, str] = {f["id"]: f["path"] for f in WATERMARK_FONTS if f["path"]}

FALLBACK_FONTS = [
    str(ASSETS_FONT),
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

WATERMARK_STYLES = [
    {"id": "pill_row", "title": "经典横排大胶囊 (仿参考图)"},
    {"id": "glass", "title": "毛玻璃圆角 (竖排)"},
    {"id": "ribbon", "title": "角落斜角飘带"},
    {"id": "capsule", "title": "紧凑竖排胶囊"},
    {"id": "gold", "title": "黑金尊享徽章"},
    {"id": "cute_glass", "title": "糖果磨砂横排"},
]

_MODEL_BADGE_RED = (229, 57, 53, 240)
_MODEL_PILL_RED = (229, 57, 53, 242)
_MODEL_CUTE_RED = (244, 63, 94, 200)
_CRACK_MODEL_NAMES = ("LTX", "TECO", "TGP", "LADEN", "DCP", "JP", "AI", "破解")

BADGE_COLORS = {
    "中字": (220, 38, 38, 235),     # Crimson Red
    "字幕": (76, 175, 80, 240),     # Fresh Green (like reference image)
    "流出": (147, 51, 234, 235),    # Royal Purple
    **{m: _MODEL_BADGE_RED for m in _CRACK_MODEL_NAMES},
    "无码": (245, 158, 11, 235),    # Amber Gold
    "8K": (14, 165, 233, 235),      # Sky Blue
    "4K": (37, 99, 235, 235),       # Sapphire Blue
}

PILL_ROW_COLORS = {
    "中字": (76, 175, 80, 242),     # Green pill for subtitle (matches reference)
    "字幕": (76, 175, 80, 242),
    **{m: _MODEL_PILL_RED for m in _CRACK_MODEL_NAMES},
    "流出": (147, 51, 234, 242),    # Purple pill
    "无码": (245, 124, 0, 242),     # Orange pill
    "8K": (2, 132, 199, 242),
    "4K": (37, 99, 235, 242),
}

CUTE_GLASS_COLORS = {
    "中字": (16, 185, 129, 200),
    "字幕": (16, 185, 129, 200),
    **{m: _MODEL_CUTE_RED for m in _CRACK_MODEL_NAMES},
    "流出": (168, 85, 247, 200),
    "无码": (249, 115, 22, 200),
    "8K": (14, 165, 233, 200),
    "4K": (59, 130, 246, 200),
}

_PREVIEW_CACHE: Dict[Tuple[str, str, str, str, bool], str] = {}


def resolve_font_path(font_id: str = "pmzd", custom_font: str = "") -> Tuple[Optional[str], bool]:
    """Resolve a preset or custom font path. Returns (resolved_path, is_custom_fallback)."""
    fid = (font_id or "pmzd").strip()
    custom = (custom_font or "").strip()

    if fid == "custom":
        if custom:
            p = Path(custom)
            candidates = [p] if p.is_absolute() else (
                [d / p for d in CUSTOM_FONT_DIRS] if ".." not in p.parts else []
            )
            for cand in candidates:
                try:
                    if cand.is_file() and cand.suffix.lower() in ALLOWED_FONT_EXTS:
                        return str(cand), False
                except OSError:
                    continue
        return None, True

    preset = FONT_PATH_MAP.get(fid)
    if preset:
        try:
            if Path(preset).is_file():
                return preset, False
        except OSError:
            pass
    return None, False


def list_custom_font_files() -> List[str]:
    """Scan JavOrganizer custom fonts directory for .ttf/.otf/.ttc files."""
    fonts_dir = CUSTOM_FONT_DIRS[0]
    if not fonts_dir.is_dir():
        return []
    found: List[str] = []
    try:
        for entry in sorted(fonts_dir.iterdir()):
            if entry.is_file() and not entry.name.startswith("._") and entry.suffix.lower() in ALLOWED_FONT_EXTS:
                found.append(str(entry))
    except OSError:
        pass
    return found


def _load_font(size: int, font_id: str = "pmzd", custom_font: str = "") -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    resolved, _ = resolve_font_path(font_id=font_id, custom_font=custom_font)
    candidates: List[str] = []
    if resolved:
        candidates.append(resolved)
    for fp in FALLBACK_FONTS:
        if fp not in candidates:
            candidates.append(fp)

    for fp in candidates:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _resolve_proxy(proxy: Optional[str], use_mp_proxy: bool) -> Optional[Dict[str, str]]:
    p = (proxy or "").strip()
    if not p and use_mp_proxy:
        try:
            from app.core.config import settings  # type: ignore

            mp_proxy = getattr(settings, "PROXY_HOST", None) or getattr(settings, "PROXY", None)
            if isinstance(mp_proxy, dict):
                return mp_proxy
            if isinstance(mp_proxy, str):
                p = mp_proxy.strip()
        except Exception:
            pass
        if not p:
            p = os.environ.get("https_proxy") or os.environ.get("http_proxy") or ""
    if p:
        if not p.startswith("http"):
            p = f"http://{p}"
        return {"http": p, "https": p}
    return None


def download_image(url: str, proxy: Optional[str] = None, use_mp_proxy: bool = True) -> Optional[Image.Image]:
    if not url:
        return None
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": url.split("/", 3)[0] + "//" + url.split("/", 3)[2] + "/" if url.startswith("http") else "",
    }
    proxies = _resolve_proxy(proxy, use_mp_proxy)
    try:
        import hashlib

        r = requests.get(url, headers=headers, proxies=proxies, timeout=20)
        if r.status_code != 200 or len(r.content) < 1024:
            return None
        final_url = str(getattr(r, "url", "") or "").lower()
        if "now_printing" in final_url or "noimage" in final_url:
            return None
        if hashlib.md5(r.content).hexdigest() == "8c6455760bf9c0c487142280fcef1877":
            return None
        img = Image.open(BytesIO(r.content))
        return img.convert("RGB")
    except Exception:
        return None


def crop_poster_from_cover(cover: Image.Image) -> Image.Image:
    """
    Crop a standard 2:3 vertical poster from a landscape, square, or slightly-tall JAV cover:
    - Classic DVD double-panel jacket (1.35 <= w/h < 1.62): right-side focus for the front cover.
    - 16:9 single-scene/amateur covers (w/h >= 1.62) and square images: center crop.
    """
    w, h = cover.size
    if h >= w * 1.40:
        return cover.copy()

    target_w = min(w, max(1, int(h * 0.675)))
    ratio = w / max(h, 1)
    if 1.35 <= ratio < 1.62:
        left = max(0, w - target_w)
    else:
        left = max(0, (w - target_w) // 2)
    return cover.crop((left, 0, min(w, left + target_w), h))


def _draw_centered_text(draw: ImageDraw.ImageDraw, box: Tuple[int, int, int, int], text: str, font, fill) -> None:
    x1, y1, x2, y2 = box
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = x1 + (x2 - x1 - tw) // 2 - bbox[0]
    ty = y1 + (y2 - y1 - th) // 2 - bbox[1]
    draw.text((tx, ty), text, font=font, fill=fill)


def apply_watermarks(
    img: Image.Image,
    badges: List[str],
    style: str = "pill_row",
    position: str = "top_left",
    font_id: str = "pmzd",
    custom_font: str = "",
) -> Image.Image:
    """Render crisp anti-aliased Chinese feature badges onto an image in 6 selectable styles."""
    if not badges:
        return img

    base = img.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    is_right = "right" in position
    is_bottom = "bottom" in position
    margin = max(6, int(min(w, h) * 0.032))

    # 1. Classic horizontal large pill row (matches user reference image: green 字幕 + red 破解)
    if style == "pill_row":
        font_size = max(10, int(min(w, h) * 0.062))
        font = _load_font(font_size, font_id=font_id, custom_font=custom_font)
        pad_x = max(7, int(font_size * 0.68))
        pad_y = max(4, int(font_size * 0.34))
        gap = max(5, int(font_size * 0.42))

        items = []
        total_w = 0
        max_bh = 0
        for b in badges:
            label = "字幕" if b == "中字" else b
            bbox = draw.textbbox((0, 0), label, font=font)
            bw = (bbox[2] - bbox[0]) + pad_x * 2
            bh = (bbox[3] - bbox[1]) + pad_y * 2
            items.append((b, label, bw, bh))
            total_w += bw
            max_bh = max(max_bh, bh)
        total_w += gap * max(0, len(items) - 1)

        cur_x = (w - margin - total_w) if is_right else margin
        by = (h - margin - max_bh) if is_bottom else margin
        for orig_b, label, bw, bh in items:
            color = PILL_ROW_COLORS.get(orig_b, (51, 65, 85, 240))
            r = bh // 2
            draw.rounded_rectangle([cur_x + 2, by + 3, cur_x + bw + 2, by + bh + 3], radius=r, fill=(0, 0, 0, 95))
            draw.rounded_rectangle([cur_x, by, cur_x + bw, by + bh], radius=r, fill=color)
            _draw_centered_text(draw, (cur_x, by, cur_x + bw, by + bh), label, font, (255, 255, 255, 255))
            cur_x += bw + gap
        return Image.alpha_composite(base, overlay).convert("RGB")

    # 2. Cute candy frosted horizontal row
    if style == "cute_glass":
        font_size = max(10, int(min(w, h) * 0.052))
        font = _load_font(font_size, font_id=font_id, custom_font=custom_font)
        pad_x = max(6, int(font_size * 0.56))
        pad_y = max(3, int(font_size * 0.30))
        gap = max(4, int(font_size * 0.36))

        items = []
        total_w = 0
        max_bh = 0
        for b in badges:
            bbox = draw.textbbox((0, 0), b, font=font)
            bw = (bbox[2] - bbox[0]) + pad_x * 2
            bh = (bbox[3] - bbox[1]) + pad_y * 2
            items.append((b, bw, bh))
            total_w += bw
            max_bh = max(max_bh, bh)
        total_w += gap * max(0, len(items) - 1)

        cur_x = (w - margin - total_w) if is_right else margin
        by = (h - margin - max_bh) if is_bottom else margin
        for b, bw, bh in items:
            color = CUTE_GLASS_COLORS.get(b, (100, 116, 139, 200))
            r = max(8, int(font_size * 0.38))
            draw.rounded_rectangle([cur_x + 2, by + 2, cur_x + bw + 2, by + bh + 2], radius=r, fill=(0, 0, 0, 80))
            draw.rounded_rectangle(
                [cur_x, by, cur_x + bw, by + bh],
                radius=r,
                fill=color,
                outline=(255, 255, 255, 210),
                width=max(2, font_size // 14),
            )
            _draw_centered_text(draw, (cur_x, by, cur_x + bw, by + bh), b, font, (255, 255, 255, 255))
            cur_x += bw + gap
        return Image.alpha_composite(base, overlay).convert("RGB")

    # 3. Diagonal corner ribbon
    if style == "ribbon":
        font_size = max(10, int(min(w, h) * 0.050))
        font = _load_font(font_size, font_id=font_id, custom_font=custom_font)
        ribbon_h = max(16, int(font_size * 1.55))
        ribbon_w = int(min(w, h) * 0.65)
        strip_gap = max(6, int(ribbon_h * 0.22))
        angle = -45 if (not is_right and not is_bottom) or (is_right and is_bottom) else 45

        for idx, b in enumerate(badges[:3]):
            color = BADGE_COLORS.get(b, (30, 41, 59, 235))
            r_img = Image.new("RGBA", (ribbon_w, ribbon_h), (0, 0, 0, 0))
            rd = ImageDraw.Draw(r_img)
            rd.rectangle([0, 0, ribbon_w, ribbon_h], fill=color)
            rd.line([(0, 2), (ribbon_w, 2)], fill=(255, 255, 255, 160), width=2)
            rd.line([(0, ribbon_h - 3), (ribbon_w, ribbon_h - 3)], fill=(255, 255, 255, 160), width=2)
            _draw_centered_text(rd, (0, 0, ribbon_w, ribbon_h), b, font, (255, 255, 255, 255))
            rot = r_img.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC)
            rw, rh = rot.size
            offset = int((idx * (ribbon_h + strip_gap)) * 1.15)
            cx = (w - rw // 2 - int(ribbon_w * 0.12) + (0 if is_right else 0)) if is_right else (-rw // 2 + int(ribbon_w * 0.36))
            cy = (h - rh // 2 - int(ribbon_w * 0.12)) if is_bottom else (-rh // 2 + int(ribbon_w * 0.36))
            if not is_right and not is_bottom:
                px, py = -rw // 4 + offset, -rh // 4 + offset
            elif is_right and not is_bottom:
                px, py = w - (3 * rw // 4) - offset, -rh // 4 + offset
            elif not is_right and is_bottom:
                px, py = -rw // 4 + offset, h - (3 * rh // 4) - offset
            else:
                px, py = w - (3 * rw // 4) - offset, h - (3 * rh // 4) - offset
            overlay.alpha_composite(rot, (px, py))
        return Image.alpha_composite(base, overlay).convert("RGB")

    # 4, 5, 6. Vertical stacked badges: glass | capsule | gold
    font_size = max(10, int(min(w, h) * 0.052))
    font = _load_font(font_size, font_id=font_id, custom_font=custom_font)
    pad_x = max(6, int(font_size * 0.52))
    pad_y = max(3, int(font_size * 0.28))
    gap = max(4, int(font_size * 0.35))
    radius = max(4, int(font_size * 0.32))

    items = []
    for b in badges:
        bbox = draw.textbbox((0, 0), b, font=font)
        bw = (bbox[2] - bbox[0]) + pad_x * 2
        bh = (bbox[3] - bbox[1]) + pad_y * 2
        items.append((b, bw, bh))

    cur_y = h - margin if is_bottom else margin
    for b, bw, bh in items:
        color = BADGE_COLORS.get(b, (51, 65, 85, 230))
        bx = (w - margin - bw) if is_right else margin
        by = (cur_y - bh) if is_bottom else cur_y
        r = bh // 2 if style == "capsule" else radius
        draw.rounded_rectangle([bx + 2, by + 3, bx + bw + 2, by + bh + 3], radius=r, fill=(0, 0, 0, 110))
        if style == "gold":
            draw.rounded_rectangle(
                [bx, by, bx + bw, by + bh],
                radius=r,
                fill=(20, 20, 24, 220),
                outline=(234, 179, 8, 245),
                width=max(2, font_size // 11),
            )
            txt_color = (250, 204, 21, 255)
        elif style == "glass":
            draw.rounded_rectangle(
                [bx, by, bx + bw, by + bh],
                radius=r,
                fill=(15, 23, 42, 185),
                outline=color,
                width=max(2, font_size // 12),
            )
            txt_color = (255, 255, 255, 255)
        else:
            draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=r, fill=color)
            txt_color = (255, 255, 255, 255)
        _draw_centered_text(draw, (bx, by, bx + bw, by + bh), b, font, txt_color)
        cur_y = (by - gap) if is_bottom else (by + bh + gap)

    return Image.alpha_composite(base, overlay).convert("RGB")


def render_style_preview_bytes(
    style: str = "pill_row",
    position: str = "top_left",
    font_id: str = "pmzd",
    custom_font: str = "",
    use_crack_model: bool = True,
) -> bytes:
    """Render a compact 2:3 sample poster with watermarks for UI style preview."""
    w, h = 300, 450
    bg = Image.new("RGB", (w, h), (28, 32, 46))
    draw = ImageDraw.Draw(bg)
    # Soft gradient backdrop
    for y in range(h):
        ratio = y / h
        r = int(34 + 30 * (1 - ratio))
        g = int(40 + 25 * (1 - ratio))
        b = int(60 + 40 * ratio)
        draw.line([(0, y), (w, y)], fill=(r, g, b))
    # Subtle decorative poster silhouette / title lines
    draw.rounded_rectangle([24, 130, w - 24, h - 75], radius=16, fill=(45, 52, 74), outline=(82, 92, 122), width=2)
    f_title = _load_font(22, font_id=font_id, custom_font=custom_font)
    f_sub = _load_font(15, font_id=font_id, custom_font=custom_font)
    _draw_centered_text(draw, (24, 210, w - 24, 250), "START-663", f_title, (226, 232, 240))
    _draw_centered_text(draw, (24, 255, w - 24, 288), "字体效果预览 · 中字 破解", f_sub, (148, 163, 184))

    _, is_custom_fallback = resolve_font_path(font_id=font_id, custom_font=custom_font)
    if font_id == "custom" and is_custom_fallback:
        f_hint = _load_font(12)
        msg = "未找到自定义字体(默认回退)" if (custom_font or "").strip() else "请在上方填写自定义字体路径"
        _draw_centered_text(draw, (24, 315, w - 24, 345), msg, f_hint, (251, 191, 36))

    sample_badges = ["中字", "LTX"] if use_crack_model else ["中字", "破解"]
    styled = apply_watermarks(
        bg,
        sample_badges,
        style=style,
        position=position,
        font_id=font_id,
        custom_font=custom_font,
    )
    buf = BytesIO()
    styled.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def render_style_preview_b64(
    style: str = "pill_row",
    position: str = "top_left",
    font_id: str = "pmzd",
    custom_font: str = "",
    use_crack_model: bool = True,
) -> str:
    key = (style, position, font_id, custom_font, bool(use_crack_model))
    if key not in _PREVIEW_CACHE:
        if len(_PREVIEW_CACHE) > 256:
            _PREVIEW_CACHE.clear()
        raw = render_style_preview_bytes(
            style=style,
            position=position,
            font_id=font_id,
            custom_font=custom_font,
            use_crack_model=use_crack_model,
        )
        _PREVIEW_CACHE[key] = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
    return _PREVIEW_CACHE[key]


def generate_artwork_files(
    out_dir: Path,
    stem: str,
    cover_url: str,
    poster_url: str = "",
    badges: Optional[List[str]] = None,
    watermark_enabled: bool = True,
    watermark_style: str = "pill_row",
    watermark_position: str = "top_left",
    watermark_thumb: bool = True,
    watermark_font: str = "pmzd",
    watermark_custom_font: str = "",
    proxy: Optional[str] = None,
    use_mp_proxy: bool = True,
    name_mode: str = "video_stem",
) -> Dict[str, Path]:
    """Download cover/poster, crop poster if needed, apply watermarks, and save JPEG files."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: Dict[str, Path] = {}
    prefix = f"{stem}-" if name_mode != "plain" else ""

    cover_img = download_image(cover_url, proxy=proxy, use_mp_proxy=use_mp_proxy)
    poster_img = download_image(poster_url, proxy=proxy, use_mp_proxy=use_mp_proxy) if poster_url else None

    if not cover_img and not poster_img:
        return saved

    if cover_img:
        fanart_path = out_dir / f"{prefix}fanart.jpg"
        cover_img.save(fanart_path, format="JPEG", quality=95)
        saved["fanart"] = fanart_path

        thumb_img = (
            apply_watermarks(
                cover_img,
                badges or [],
                style=watermark_style,
                position=watermark_position,
                font_id=watermark_font,
                custom_font=watermark_custom_font,
            )
            if (watermark_enabled and watermark_thumb and badges)
            else cover_img
        )
        thumb_path = out_dir / f"{prefix}thumb.jpg"
        thumb_img.save(thumb_path, format="JPEG", quality=95)
        saved["thumb"] = thumb_path

    if poster_img is not None and cover_img is not None:
        if poster_img.height < 350 or poster_img.width < 240 or cover_img.height >= poster_img.height * 1.25:
            poster_img = None

    if poster_img is None and cover_img is not None:
        poster_img = crop_poster_from_cover(cover_img)

    if poster_img is not None:
        if poster_img.height < poster_img.width * 1.40:
            poster_img = crop_poster_from_cover(poster_img)
        if poster_img.width < 360:
            new_w = 400
            new_h = max(1, int(poster_img.height * (new_w / poster_img.width)))
            poster_img = poster_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        if watermark_enabled and badges:
            poster_img = apply_watermarks(
                poster_img,
                badges,
                style=watermark_style,
                position=watermark_position,
                font_id=watermark_font,
                custom_font=watermark_custom_font,
            )
        poster_path = out_dir / f"{prefix}poster.jpg"
        poster_img.save(poster_path, format="JPEG", quality=95)
        saved["poster"] = poster_path

    return saved
