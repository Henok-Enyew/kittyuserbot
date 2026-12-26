# Text stickers: 18 styles, English and Amharic mixed freely. Pure Pillow (no Telegram).
#
#   data, style = render_sticker("ሰላም Kitty", "neon")     # WebP bytes, 512 px on the long side
#   data, style = render_sticker("hi", family="clean")     # a random style from one family
#   jpeg = render_sheet("ሰላም Kitty")                      # every style in one preview image
#   find_style("neon") / find_style("3") / find_style("3d")
#
# Effect sizes (outlines, glow, shadow, 3D depth, box padding) are given per 100 px
# of font size, so a style looks the same for one word or a paragraph. Letters the
# style font lacks (Amharic) are drawn with the bundled Noto Sans Ethiopic at the
# style's weight (see fontmix.py). Emoji can't be drawn and are left out.

import colorsys
import os
import random
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageDraw, ImageFilter

from .fontmix import FONTS_DIR, STYLES_DIR, drawable, get_font, runs
from .kittycard import gradient

STICKER = 512  # Telegram: the long side of a static sticker
CANVAS = 1600  # working size; the result is trimmed and scaled down (smooth edges)
MAX_CHARS = 280
_W, _K = (255, 255, 255), (0, 0, 0)


@dataclass(frozen=True)
class Style:
    key: str
    title: str
    font: str  # file in helpers/fonts or helpers/styles
    family: str = "fancy"  # fancy: .sttxt's random pool · clean: .stcr's
    upper: bool = False
    weight: int = 800  # weight of the Amharic letters (100-900)
    fill: tuple = (_W,)  # one color, top-to-bottom gradient stops, or () for random colors
    rainbow: bool = False  # cycle the fill colors letter by letter
    strokes: tuple = ()  # ((width, rgb), ...) outlines, outermost first
    shadow: tuple = None  # (dx, dy, blur, rgba)
    glow: tuple = ()  # ((radius, rgba), ...)
    extrude: tuple = None  # (depth, rgb): 3D block toward the bottom right
    glitch: float = 0  # offset of the cyan / magenta copies
    box: tuple = None  # (rgba, corner radius, padding): bubble behind the text
    marker: tuple = None  # rgba highlighter stripe behind each line
    tilt: float = 0  # degrees, counter-clockwise
    aliases: tuple = ()


STYLES = (
    Style("comic", "Comic pop", "bangers.ttf", upper=True, weight=900, fill=((255, 214, 10),),
          strokes=((16, _K),), shadow=(7, 7, 0, (0, 0, 0, 255)), tilt=4, aliases=("pop", "comics")),
    Style("neon", "Neon sign", "righteous.ttf", weight=600, fill=((255, 236, 250),), strokes=((3, (255, 60, 190)),),
          glow=((12, (255, 40, 180, 235)), (30, (255, 0, 150, 150))), aliases=("glow",)),
    Style("fire", "On fire", "blackopsone.ttf", upper=True, weight=900,
          fill=((255, 246, 140), (255, 160, 0), (215, 25, 0)), strokes=((8, (70, 0, 0)),),
          glow=((22, (255, 90, 0, 230)),), aliases=("flame", "hot")),
    Style("3d", "Retro 3D", "righteous.ttf", upper=True, weight=900, fill=((255, 95, 175),), strokes=((5, _W),),
          extrude=(20, (70, 25, 120)), aliases=("retro", "block")),
    Style("chrome", "Chrome", "orbitron.ttf", upper=True, weight=900,
          fill=(_W, (185, 195, 215), (70, 80, 105), (225, 232, 245), (130, 140, 165)),
          strokes=((10, (18, 22, 40)), (3, (235, 240, 250))), shadow=(0, 6, 8, (0, 0, 0, 150)),
          aliases=("metal", "silver")),
    Style("candy", "Candy", "lobster.ttf", weight=800, fill=((255, 150, 205), (175, 95, 255)), strokes=((13, _W),),
          shadow=(0, 7, 10, (120, 0, 120, 150)), aliases=("sweet", "pink")),
    Style("gold", "Gold", "pacifico.ttf", weight=700, fill=((255, 240, 160), (235, 175, 45), (165, 105, 15)),
          strokes=((7, (85, 48, 0)),), glow=((16, (255, 205, 70, 150)),), aliases=("lux", "golden")),
    Style("pixel", "Pixel terminal", "pressstart.ttf", upper=True, weight=600, fill=((60, 255, 120),),
          glow=((8, (0, 255, 90, 170)),), box=((8, 14, 12, 240), 10, 22), aliases=("matrix", "8bit")),
    Style("horror", "Slime horror", "creepster.ttf", upper=True, weight=900, fill=((170, 255, 70), (40, 165, 20)),
          strokes=((7, (12, 32, 0)),), glow=((20, (90, 255, 0, 150)),), aliases=("scary", "slime", "zombie")),
    Style("glitch", "Glitch", "orbitron.ttf", upper=True, weight=800, fill=(_W,), strokes=((3, (25, 25, 35)),),
          glitch=5, aliases=("cyber",)),
    Style("ice", "Ice", "righteous.ttf", weight=700, fill=(_W, (175, 232, 255), (85, 170, 255)),
          strokes=((7, (10, 60, 140)),), glow=((16, (120, 220, 255, 190)),), aliases=("frozen", "cold")),
    Style("rainbow", "Rainbow", "bangers.ttf", upper=True, weight=900, rainbow=True,
          fill=((255, 59, 48), (255, 149, 0), (255, 214, 10), (52, 199, 89), (10, 132, 255), (175, 82, 222)),
          strokes=((15, _K), (7, _W)), shadow=(6, 6, 0, (0, 0, 0, 255)), aliases=("pride", "colors")),
    Style("bubble", "Chat bubble", "ProductSans-BoldItalic.ttf", family="clean", weight=700, fill=(_W,),
          box=((10, 132, 255, 255), 45, 34), aliases=("imessage", "blue")),
    Style("tag", "Story tag", "ProductSans-BoldItalic.ttf", family="clean", weight=700, fill=((20, 20, 24),),
          box=((255, 255, 255, 255), 22, 26), aliases=("label", "insta")),
    Style("marker", "Highlighter", "ProductSans-BoldItalic.ttf", family="clean", weight=700, fill=((20, 20, 24),),
          marker=(255, 226, 0, 215), aliases=("highlight",)),
    Style("meme", "Meme caption", "impact.ttf", family="clean", upper=True, weight=900, fill=(_W,),
          strokes=((10, _K),), aliases=("impact", "classic")),
    Style("color", "Plain color", "ProductSans-BoldItalic.ttf", family="clean", weight=800, fill=(),
          shadow=(0, 4, 7, (0, 0, 0, 120)), aliases=("plain", "simple")),
    Style("gradient", "Gradient", "righteous.ttf", family="clean", weight=800, fill=(),
          shadow=(0, 4, 7, (0, 0, 0, 120)), aliases=("grad", "duo")),
)


def find_style(name):
    """Style by key, alias or number (1-based), or None."""
    key = str(name or "").strip().lower().lstrip("-")
    if key.isdigit():
        i = int(key) - 1
        return STYLES[i] if 0 <= i < len(STYLES) else None
    for st in STYLES:
        if key == st.key or key in st.aliases:
            return st
    return None


def style_list() -> str:
    """'1 comic · 2 neon · ...' for help texts."""
    return " · ".join(f"{i} {st.key}" for i, st in enumerate(STYLES, 1))


def _font_path(name: str) -> str:
    for folder in (FONTS_DIR, STYLES_DIR):
        path = os.path.join(folder, name)
        if os.path.exists(path):
            return path
    return os.path.join(STYLES_DIR, "ProductSans-BoldItalic.ttf")


def clean_text(text: str, style: Style = None) -> str:
    """Drop what can't be drawn (emoji), tidy spaces per line, drop empty lines, cap the length."""
    path = _font_path((style or STYLES[0]).font)
    lines = [drawable(line, path) for line in str(text or "").splitlines()]
    return "\n".join(line for line in lines if line)[:MAX_CHARS]


def can_draw(text: str, style: Style = None) -> bool:
    """False when nothing in text can be drawn (only emoji, for example)."""
    return bool(clean_text(text, style))


# ─────────────────────────────── layout ───────────────────────────────


def _width(text, path, weight, size) -> float:
    return sum(get_font(p, size, w).getlength(chunk) for chunk, p, w in runs(text, path, weight))


def _wrap(text, path, weight, size, max_w):
    """(lines, broke): word-wrap to max_w; a word wider than a line is broken by letters."""
    out, broke = [], False
    for para in text.split("\n"):
        cur = ""
        for word in para.split():
            trial = f"{cur} {word}" if cur else word
            if cur and _width(trial, path, weight, size) > max_w:
                out.append(cur)
                cur = word
            else:
                cur = trial
            while len(cur) > 1 and _width(cur, path, weight, size) > max_w:
                cut = len(cur) - 1
                while cut > 1 and _width(cur[:cut], path, weight, size) > max_w:
                    cut -= 1
                out.append(cur[:cut])
                cur = cur[cut:]
                broke = True
        if cur:
            out.append(cur)
    return out, broke


def _metrics(line_runs, size):
    asc = desc = 0
    for _chunk, p, w in line_runs:
        a, d = get_font(p, size, w).getmetrics()
        asc, desc = max(asc, a), max(desc, d)
    return asc, desc


def _layout(text, style, canvas):
    """(font size, [(runs, x, baseline, width, ascent, descent)]) centred on the canvas."""
    path = _font_path(style.font)
    margin = (style.strokes[0][0] if style.strokes else 0) + (style.extrude[0] if style.extrude else 0)
    margin += style.box[2] if style.box else 0
    size = int(canvas * 0.19)
    while True:
        extra = 2 * margin * size / 100
        max_w, max_h = canvas * 0.70 - extra, canvas * 0.62 - extra
        lines, broke = _wrap(text, path, style.weight, size, max_w)
        rows = []
        for line in lines:
            lr = runs(line, path, style.weight)
            rows.append((lr, sum(get_font(p, size, w).getlength(c) for c, p, w in lr)) + _metrics(lr, size))
        gap = size * 0.12
        block_h = sum(a + d for _r, _w, a, d in rows) + gap * (len(rows) - 1)
        widest = max((wd for _r, wd, _a, _d in rows), default=0)
        fits = widest <= max_w and block_h <= max_h and (not broke or size <= canvas * 0.07)
        if fits or size <= canvas * 0.02:  # break a word by letters only once the text is small
            break
        size = int(size * 0.92)
    y = (canvas - block_h) / 2
    placed = []
    for lr, wd, a, d in rows:
        placed.append((lr, (canvas - wd) / 2, y + a, wd, a, d))
        y += a + d + gap
    return size, placed


# ─────────────────────────────── drawing ───────────────────────────────


def _draw(draw, placed, size, fill, stroke=0, stroke_fill=None, dx=0, dy=0, colors=None):
    """Draw the laid-out text; colors cycles a palette letter by letter."""
    i = 0
    for lr, x, base, _wd, _a, _d in placed:
        for chunk, p, w in lr:
            fnt = get_font(p, size, w)
            if colors:
                for ch in chunk:
                    col = colors[i % len(colors)]
                    draw.text((x + dx, base + dy), ch, font=fnt, fill=col, anchor="ls", stroke_width=stroke,
                              stroke_fill=stroke_fill if stroke_fill is not None else col)
                    x += fnt.getlength(ch)
                    i += 1 if ch.strip() else 0
            else:
                draw.text((x + dx, base + dy), chunk, font=fnt, fill=fill, anchor="ls", stroke_width=stroke,
                          stroke_fill=stroke_fill if stroke_fill is not None else fill)
                x += fnt.getlength(chunk)


def _mask(placed, size, canvas, stroke=0) -> Image.Image:
    m = Image.new("L", (canvas, canvas), 0)
    _draw(ImageDraw.Draw(m), placed, size, 255, stroke, 255)
    return m


def _colored(mask, rgba) -> Image.Image:
    layer = Image.new("RGBA", mask.size, tuple(rgba[:3]) + (0,))
    alpha = rgba[3] if len(rgba) > 3 else 255
    layer.putalpha(mask.point(lambda v: v * alpha // 255))
    return layer


def _ramp(stops, h) -> Image.Image:
    """1 px wide column fading through stops over h px."""
    h = max(2, int(h))
    col = Image.new("RGB", (1, h))
    n = len(stops) - 1
    for y in range(h):
        t = y / (h - 1) * n
        i = min(int(t), n - 1)
        f = t - i
        a, b = stops[i], stops[i + 1]
        col.putpixel((0, y), tuple(int(a[c] + (b[c] - a[c]) * f) for c in range(3)))
    return col


def _gradient_layer(stops, placed, mask) -> Image.Image:
    """Canvas image with the gradient run top to bottom over the ink of each line."""
    layer = Image.new("RGB", mask.size, stops[-1])
    for _r, _x, base, _w, asc, desc in placed:
        band = (0, max(0, int(base - asc)), mask.width, min(mask.height, int(base + desc) + 1))
        ink = mask.crop(band).getbbox()
        if ink:
            top, h = band[1] + ink[1], ink[3] - ink[1]
            layer.paste(_ramp(stops, h).resize((mask.width, max(2, h))), (0, top))
    return layer


def _vivid(rnd, n):
    h = rnd.random()
    out = []
    for k in range(n):
        r, g, b = colorsys.hsv_to_rgb((h + k * 0.33) % 1, rnd.uniform(0.7, 0.95), rnd.uniform(0.92, 1.0))
        out.append((int(r * 255), int(g * 255), int(b * 255)))
    return tuple(out)


def compose(text: str, style: Style, scale: float = 1.0, rnd=None):
    """The sticker as a trimmed RGBA image (any size), or None when nothing can be drawn."""
    rnd = rnd or random
    canvas = int(CANVAS * scale)
    text = clean_text(text.upper() if style.upper else text, style)
    if not text:
        return None
    size, placed = _layout(text, style, canvas)
    px = lambda v: max(1, round(v * size / 100))
    outer = px(style.strokes[0][0]) if style.strokes else 0
    fill = style.fill or _vivid(rnd, 1 if style.key == "color" else 2)
    img = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    top = min(b - a for _r, _x, b, _w, a, _d in placed)
    bottom = max(b + d for _r, _x, b, _w, _a, d in placed)
    left = min(x for _r, x, _b, _w, _a, _d in placed)
    right = max(x + w for _r, x, _b, w, _a, _d in placed)

    if style.box:
        rgba, radius, pad = style.box
        p = px(pad)
        ImageDraw.Draw(img).rounded_rectangle((left - p, top - p * 0.8, right + p, bottom + p * 0.8), radius=px(radius),
                                              fill=rgba)
    if style.marker:
        d = ImageDraw.Draw(img)
        for _r, x, b, w, a, dsc in placed:
            d.rounded_rectangle((x - px(10), b - a * 0.62, x + w + px(10), b + dsc * 0.55), radius=px(6),
                                fill=style.marker)
    if style.shadow:
        dx, dy, blur, rgba = style.shadow
        sh = _colored(_mask(placed, size, canvas, outer), rgba)
        moved = Image.new("RGBA", sh.size, (0, 0, 0, 0))
        moved.paste(sh, (px(dx), px(dy)))
        if blur:
            moved = moved.filter(ImageFilter.GaussianBlur(px(blur)))
        img.alpha_composite(moved)
    for radius, rgba in style.glow:
        m = _mask(placed, size, canvas, outer + px(radius) // 3).filter(ImageFilter.GaussianBlur(px(radius)))
        img.alpha_composite(_colored(m, rgba))
    if style.extrude:
        depth, rgb = style.extrude
        d = ImageDraw.Draw(img)
        steps = px(depth)
        for i in range(steps, 0, -1):
            k = 0.55 + 0.45 * (1 - i / steps)  # darker toward the back
            col = tuple(int(c * k) for c in rgb)
            _draw(d, placed, size, col, outer, col, dx=i * 0.75, dy=i)
    if style.glitch:
        g = px(style.glitch)
        for rgba, sx in (((0, 240, 255, 210), -g), ((255, 0, 200, 210), g)):
            layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
            _draw(ImageDraw.Draw(layer), placed, size, rgba, outer, rgba, dx=sx, dy=sx * 0.3)
            img.alpha_composite(layer)
    draw = ImageDraw.Draw(img)
    for w, rgb in style.strokes:
        _draw(draw, placed, size, rgb, px(w), rgb)
    if style.rainbow:
        _draw(draw, placed, size, None, colors=fill)
    elif len(fill) == 1:
        _draw(draw, placed, size, fill[0])
    else:
        mask = _mask(placed, size, canvas)
        grad = _gradient_layer(fill, placed, mask).convert("RGBA")
        grad.putalpha(mask)
        img.alpha_composite(grad)
    if style.tilt:
        img = img.rotate(style.tilt, resample=Image.BICUBIC, expand=True)
    box = img.getbbox()
    if not box:
        return None
    m = int(12 * scale)
    return img.crop((max(0, box[0] - m), max(0, box[1] - m), min(img.width, box[2] + m), min(img.height, box[3] + m)))


def _scaled(img: Image.Image, long_side: int) -> Image.Image:
    k = long_side / max(img.size)
    size = (max(1, round(img.width * k)), max(1, round(img.height * k)))
    return img.convert("RGBa").resize(size, Image.LANCZOS).convert("RGBA")  # premultiplied: no dark fringes


def render_sticker(text: str, key=None, family: str = "fancy", rnd=None):
    """(WebP bytes, Style). key: style name/number, or None for a random one from family."""
    rnd = rnd or random
    style = find_style(key) if key else rnd.choice([s for s in STYLES if s.family == family])
    if style is None:
        raise ValueError(f"no style {key!r}")
    img = compose(text, style, rnd=rnd)
    if img is None:
        raise ValueError("nothing to draw")
    buf = BytesIO()
    _scaled(img, STICKER).save(buf, "WEBP", quality=92)
    return buf.getvalue(), style


def render_sheet(text: str, rnd=None) -> bytes:
    """JPEG preview of every style, numbered, drawn with the given text."""
    rnd = rnd or random
    cols, tile, gap, label_h, head = 3, 320, 30, 52, 150
    rows = (len(STYLES) + cols - 1) // cols
    width = cols * tile + (cols + 1) * gap
    height = head + rows * (tile + label_h + gap) + gap
    sheet = gradient((width // 8, height // 8), (34, 36, 66), (16, 18, 36)).resize((width, height)).convert("RGBA")
    draw = ImageDraw.Draw(sheet)
    title = _font_path("ProductSans-BoldItalic.ttf")
    light = _font_path("ProductSans-Light.ttf")
    _label(draw, (gap, 40), "Sticker styles", title, 56, (255, 255, 255))
    _label(draw, (gap, 108), ".sttxt -neon <text>   ·   .stcr -bubble <text>   ·   number or name", light, 28,
           (190, 196, 230))
    for i, st in enumerate(STYLES):
        col, row = i % cols, i // cols
        x0 = gap + col * (tile + gap)
        y0 = head + row * (tile + label_h + gap)
        card = Image.new("RGBA", (tile, tile + label_h), (0, 0, 0, 0))
        ImageDraw.Draw(card).rounded_rectangle((0, 0, tile - 1, tile + label_h - 1), radius=24, fill=(255, 255, 255, 20))
        sheet.alpha_composite(card, (x0, y0))
        sticker = compose(text, st, scale=0.4, rnd=rnd)
        if sticker is not None:
            s = _scaled(sticker, tile - 40)
            sheet.alpha_composite(s, (x0 + (tile - s.width) // 2, y0 + (tile - s.height) // 2))
            draw = ImageDraw.Draw(sheet)
        _label(draw, (x0 + 22, y0 + tile + 6), f"{i + 1} · {st.key}", title, 30, (255, 214, 10))
        _label(draw, (x0 + tile - 22, y0 + tile + 12), st.family, light, 22, (190, 196, 230), right=True)
    buf = BytesIO()
    sheet.convert("RGB").save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _label(draw, xy, text, path, size, fill, right=False):
    x, y = xy
    lr = runs(text, path, 600)
    if right:
        x -= sum(get_font(p, size, w).getlength(c) for c, p, w in lr)
    base = y + get_font(path, size).getmetrics()[0]
    for chunk, p, w in lr:
        fnt = get_font(p, size, w)
        draw.text((x, base), chunk, font=fnt, fill=fill, anchor="ls")
        x += fnt.getlength(chunk)
