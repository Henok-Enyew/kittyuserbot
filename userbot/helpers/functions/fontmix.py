# Mixed-script text for Pillow images (cards, stickers).
#
# A style font (Bangers, Product Sans...) usually has no Amharic letters, so text is
# split into runs: each run uses the style font when it has the letters, else the
# bundled Noto Sans Ethiopic (helpers/fonts, SIL Open Font License) at a weight
# that suits the style. Emoji and letters no font has are dropped.
#
#   for chunk, path, weight in runs("Hello ሰላም", BANGERS, weight=900):
#       fnt = get_font(path, 120, weight)

import glob
import os
from functools import lru_cache

from PIL import ImageFont

FONTS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fonts")
STYLES_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "styles")
ETHIOPIC_FONT = os.path.join(FONTS_DIR, "NotoSansEthiopic.ttf")  # variable: weight 100-900
_SYSTEM_ETHIOPIC = (
    "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Bold.ttf",
    "/usr/share/fonts/truetype/abyssinica/AbyssinicaSIL-Regular.ttf",
)


@lru_cache(maxsize=1)
def ethiopic_font():
    """Path of a font with Ethiopic letters: the bundled one, else an installed one, else None."""
    for path in (ETHIOPIC_FONT,) + _SYSTEM_ETHIOPIC:
        if os.path.exists(path):
            return path
    hits = glob.glob("/usr/share/fonts/**/*Ethiopic*.[ot]tf", recursive=True)
    hits.sort(key=lambda p: ("Serif" in p, p))
    return hits[0] if hits else None


@lru_cache(maxsize=32)
def glyphs(path) -> frozenset:
    """Code points a font can draw."""
    if not path:
        return frozenset()
    try:
        from fontTools.ttLib import TTFont

        return frozenset(TTFont(path, lazy=True).getBestCmap().keys())
    except Exception:
        return frozenset(range(32, 0x250))  # assume basic Latin + Latin-ext


@lru_cache(maxsize=512)
def get_font(path, size: int, weight: int = None, width: int = None):
    """Cached FreeTypeFont; weight (100-900) and width (% of normal) pick a variable font's instance."""
    try:
        fnt = ImageFont.truetype(path, max(1, int(size)))
    except Exception:
        return ImageFont.load_default()
    if weight or width:
        try:
            want = {b"Weight": weight, "Weight": weight, b"Width": width, "Width": width}
            values = []
            for a in fnt.get_variation_axes():
                v = want.get(a["name"])
                values.append(a["default"] if v is None else max(a["minimum"], min(a["maximum"], v)))
            fnt.set_variation_by_axes(values)
        except Exception:
            pass  # not a variable font, or FreeType without variation support
    return fnt


def runs(text: str, primary: str, weight: int = 700, fallback: str = None) -> list:
    """[(chunk, font path, weight or None)] covering the drawable letters of text."""
    fb = fallback or ethiopic_font()
    has_p, has_f = glyphs(primary), glyphs(fb)
    out, cur, cur_key = [], "", None
    for ch in text:
        if ch in "  ":
            key = cur_key or (primary, None)
        elif ord(ch) in has_p:
            key = (primary, None)
        elif ord(ch) in has_f:
            key = (fb, weight)
        else:
            continue  # emoji and letters no font here has
        if key != cur_key and cur:
            out.append((cur,) + cur_key)
            cur = ""
        cur_key = key
        cur += ch
    if cur:
        out.append((cur,) + cur_key)
    return out


def drawable(text: str, primary: str) -> str:
    """The part of text that can be drawn (no emoji), spaces tidied."""
    return "".join(r[0] for r in runs(" ".join(str(text or "").split()), primary)).strip()
