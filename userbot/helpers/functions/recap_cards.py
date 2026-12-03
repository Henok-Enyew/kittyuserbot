# Recap story cards (1080x1920) drawn with Pillow: paper, ink, electric blue, lime, pink and
# orange, huge Archivo numbers, tracked small-caps labels, starbursts and ringed avatars.
# Amharic is drawn with the bundled Noto Sans Ethiopic (fontmix). No Telegram code here.
#
#   paths = render_all(recap, Assets(avatars={id: PIL.Image}, me=PIL.Image, emoji={key: PIL.Image}), out_dir)
#   needed_emojis(recap) -> the emoji images the cards would like (the plugin fetches them)
#
# Cards with nothing to show are skipped. Each card is drawn at 2x and scaled down, so
# circles, bars and rays come out smooth.

import math
import os
import zlib
from datetime import date, datetime

from PIL import Image, ImageDraw, ImageOps

from .fontmix import FONTS_DIR, drawable, get_font, runs
from .recap_stats import MONTHS, WEEKDAYS, Recap, emoji_key, fmt_dur, fmt_secs, hour_label, human_bytes, nice_date
from .wrapped_card import compact

W, H, SS = 1080, 1920, 2
X0, X1 = 72, 1008  # side margins
CW = X1 - X0
ARCHIVO = os.path.join(FONTS_DIR, "Archivo.ttf")

PAPER, INK, GREY, SOFT, WHITE = (242, 241, 236), (17, 17, 17), (118, 116, 110), (210, 207, 198), (255, 255, 255)
BLUE, LIME, PINK, ORANGE = (36, 64, 255), (190, 242, 46), (255, 80, 160), (255, 122, 26)
GREEN, PURPLE, TEAL = (28, 196, 106), (124, 77, 255), (0, 182, 196)
RINGS = (LIME, ORANGE, BLUE, PINK, GREEN, PURPLE)
MEDIA_COLORS = {"Just words": BLUE, "Photos": ORANGE, "Stickers": PINK, "Voice notes": GREEN, "Videos": PURPLE,
                "Video messages": TEAL, "GIFs": LIME, "Links": INK, "Files & music": (150, 147, 140),
                "Polls, places & more": SOFT}


def mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def clean(text, fallback="?") -> str:
    """What can be drawn (emoji dropped), spaces tidied."""
    return drawable(" ".join(str(text or "").split()), ARCHIVO) or fallback


class Assets:
    def __init__(self, avatars=None, me=None, emoji=None):
        self.avatars = avatars or {}  # chat / user id -> PIL image
        self.me = me  # your profile photo
        self.emoji = emoji or {}  # emoji_key -> PIL RGBA image


# ─────────────────────────────── canvas ───────────────────────────────


class Card:
    """A 1080x1920 canvas in design pixels; drawn at SS x."""

    def __init__(self, bg, ink=INK, sub=GREY):
        self.bg, self.ink, self.sub = bg, ink, sub
        self.im = Image.new("RGB", (W * SS, H * SS), bg)
        self.d = ImageDraw.Draw(self.im)

    # ── type ──
    @staticmethod
    def _font(path, size, weight, width):
        if path == ARCHIVO:
            return get_font(ARCHIVO, max(1, round(size * SS)), weight, width)
        return get_font(path, max(1, round(size * SS)), min(900, weight), min(100, width))

    def measure(self, text, size, weight=800, width=100, track=0.0) -> float:
        total = 0.0
        for chunk, path, _w in runs(str(text), ARCHIVO, weight):
            total += self._font(path, size, weight, width).getlength(chunk) / SS + track * size * len(chunk)
        return total

    def text(self, x, base, text, size, color=None, weight=800, width=100, track=0.0, anchor="l"):
        """Draw on a baseline; anchor l / m / r. Returns the right edge."""
        text = str(text)
        w = self.measure(text, size, weight, width, track)
        x -= w if anchor == "r" else w / 2 if anchor == "m" else 0
        cx = x * SS
        for chunk, path, _w in runs(text, ARCHIVO, weight):
            fnt = self._font(path, size, weight, width)
            if track:
                for ch in chunk:
                    self.d.text((cx, base * SS), ch, font=fnt, fill=color or self.ink, anchor="ls")
                    cx += fnt.getlength(ch) + track * size * SS
            else:
                self.d.text((cx, base * SS), chunk, font=fnt, fill=color or self.ink, anchor="ls")
                cx += fnt.getlength(chunk)
        return x + w

    def label(self, x, base, text, color=None, size=26, anchor="l"):
        return self.text(x, base, str(text).upper(), size, color or self.sub, weight=700, width=112, track=0.26,
                         anchor=anchor)

    def fit(self, text, max_w, size, weight=900, width=100, min_size=20) -> float:
        while size > min_size and self.measure(text, size, weight, width) > max_w:
            size *= 0.95
        return size

    def ellipsize(self, text, max_w, size, weight=800, width=100) -> str:
        text = str(text)
        if self.measure(text, size, weight, width) <= max_w:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.measure(text[:mid].rstrip() + "…", size, weight, width) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo].rstrip() + "…"

    def wrap(self, text, size, max_w, weight=500, width=100) -> list:
        lines, cur = [], ""
        for word in str(text).split():
            trial = f"{cur} {word}" if cur else word
            if cur and self.measure(trial, size, weight, width) > max_w:
                lines.append(cur)
                cur = word
            else:
                cur = trial
        if cur:
            lines.append(cur)
        return lines

    def para(self, x, base, text, size, max_w, color=None, weight=500, width=100, lead=1.28, max_lines=6,
             anchor="l") -> float:
        """Wrapped text; returns the last baseline."""
        lines = self.wrap(text, size, max_w, weight, width)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = self.ellipsize(lines[-1] + " …", max_w, size, weight, width)
        for i, line in enumerate(lines):
            self.text(x, base + i * size * lead, line, size, color, weight, width, anchor=anchor)
        return base + (len(lines) - 1) * size * lead

    def rich(self, x, base, parts, size, max_w=CW, anchor="l"):
        """One line of styled parts: (text, {"w": weight, "c": color, "pill": bg, "pc": pill text color})."""
        while size > 20:
            pad = size * 0.38
            widths = [self.measure(t, size, st.get("w", 700)) + (2 * pad if st.get("pill") else 0) for t, st in parts]
            if sum(widths) <= max_w:
                break
            size *= 0.95
        total = sum(widths)
        x -= total if anchor == "r" else total / 2 if anchor == "m" else 0
        for (t, st), wd in zip(parts, widths):
            if st.get("pill"):
                self.rrect((x, base - size * 0.86, x + wd, base + size * 0.3), size * 0.58, st["pill"])
                self.text(x + pad, base, t, size, st.get("pc", WHITE), st.get("w", 700))
            else:
                self.text(x, base, t, size, st.get("c", self.ink), st.get("w", 700))
            x += wd

    # ── shapes ──
    def rrect(self, box, r, fill):
        self.d.rounded_rectangle([v * SS for v in box], radius=r * SS, fill=fill)

    def rect(self, box, fill):
        self.d.rectangle([v * SS for v in box], fill=fill)

    def circle(self, cx, cy, r, fill=None, outline=None, width=0):
        self.d.ellipse([(cx - r) * SS, (cy - r) * SS, (cx + r) * SS, (cy + r) * SS], fill=fill, outline=outline,
                       width=int(width * SS))

    def ray(self, x0, y0, x1, y1, w, color):
        self.d.line([(x0 * SS, y0 * SS), (x1 * SS, y1 * SS)], fill=color, width=max(1, int(w * SS)))
        self.circle(x0, y0, w / 2, color)
        self.circle(x1, y1, w / 2, color)

    def star(self, cx, cy, ro, ri, n, color, rot=0.0):
        pts = []
        for i in range(n * 2):
            a = math.radians(rot + i * 180 / n)
            r = ro if i % 2 == 0 else ri
            pts.append(((cx + r * math.cos(a)) * SS, (cy + r * math.sin(a)) * SS))
        self.d.polygon(pts, fill=color)

    def sunburst(self, cx, cy, r0, r1, n, a0, a1, w, color):
        for i in range(n):
            a = math.radians(a0 + (a1 - a0) * i / max(1, n - 1))
            c, s = math.cos(a), math.sin(a)
            self.ray(cx + r0 * c, cy + r0 * s, cx + r1 * c, cy + r1 * s, w, color)

    def photo(self, img, cx, cy, d):
        side = max(2, int(d * SS))
        im = ImageOps.fit(img.convert("RGB"), (side, side), Image.LANCZOS)
        mask = Image.new("L", (side, side), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=255)
        self.im.paste(im, (int((cx - d / 2) * SS), int((cy - d / 2) * SS)), mask)

    def sticker(self, img, x, y, size):
        side = max(2, int(size * SS))
        im = img.convert("RGBA").resize((side, side), Image.LANCZOS)
        self.im.paste(im, (int(x * SS), int(y * SS)), im)

    def avatar(self, cx, cy, d, img, name, ring=None, spikes=False):
        """Round photo (or initials) with a colored ring."""
        if ring:
            if spikes:
                for i in range(8):
                    a = math.radians(i * 45 - 90)
                    tip, base_r, half = d / 2 + 24, d / 2 + 8, math.radians(9)
                    pts = [((cx + tip * math.cos(a)) * SS, (cy + tip * math.sin(a)) * SS),
                           ((cx + base_r * math.cos(a - half)) * SS, (cy + base_r * math.sin(a - half)) * SS),
                           ((cx + base_r * math.cos(a + half)) * SS, (cy + base_r * math.sin(a + half)) * SS)]
                    self.d.polygon(pts, fill=ring)
                self.circle(cx, cy, d / 2 + 5, WHITE)
            else:
                self.circle(cx, cy, d / 2 + 9, ring)
                self.circle(cx, cy, d / 2 + 3, WHITE)
        if img is not None:
            self.photo(img, cx, cy, d)
            return
        col = RINGS[zlib.crc32(str(name).encode()) % len(RINGS)]
        self.circle(cx, cy, d / 2, col)
        initial = (clean(name, "?").strip() or "?")[:1].upper()
        self.text(cx, cy + d * 0.18, initial, d * 0.48, INK if col in (LIME, SOFT) else WHITE, 900, anchor="m")

    def footer(self, text, color=None):
        self.label(W / 2, H - 58, text, color or self.sub, size=22, anchor="m")

    def finish(self) -> Image.Image:
        return self.im.resize((W, H), Image.LANCZOS)


# ─────────────────────────────── helpers ───────────────────────────────


def _period(r: Recap) -> str:
    if r.all_time:
        return "ALL TIME"
    return r.label


def _is_current(r: Recap) -> bool:
    return not r.all_time and r.now is not None and r.label == str(r.now.year)


def _first_year(r: Recap):
    return min(r.years) if r.years else None


def _foot(r: Recap) -> str:
    who = f"@{r.username}" if r.username else clean(r.me_name)
    return f"KittyUserbot · {who} · {'all-time' if r.all_time else r.label} recap"


def _emoji(card, A, key, x, y, size):
    img = A.emoji.get(emoji_key(key)) if key else None
    if img is not None:
        card.sticker(img, x, y, size)
        return True
    return False


def _bars(c, values, labels, top, bottom, hi_color=BLUE, lo_color=SOFT, stub_from=None):
    """Rounded bars across the content width; the biggest in hi_color."""
    n = len(values)
    if not n:
        return
    gap = 14 if n <= 14 else 8
    bw = (CW - gap * (n - 1)) / n
    peak = max(values) or 1
    hi = values.index(max(values))
    for i, v in enumerate(values):
        x = X0 + i * (bw + gap)
        h = max(bw * 0.3, (bottom - top) * v / peak) if v else bw * 0.3
        stub = stub_from is not None and i >= stub_from
        col = hi_color if i == hi and v else (mix(lo_color, PAPER, 0.5) if stub else lo_color)
        c.rrect((x, bottom - h, x + bw, bottom), bw / 2, col)
        if labels:
            c.label(x + bw / 2, bottom + 52, labels[i], c.sub, size=24 if n <= 12 else 20, anchor="m")


# ─────────────────────────────── the cards ───────────────────────────────


_CLUSTER = [(0, 0, 156)] + [(140 * math.cos(math.radians(a)), 140 * math.sin(math.radians(a)), 106)
                            for a in (270, 330, 30, 90, 150, 210)] + \
           [(254 * math.cos(math.radians(a)), 254 * math.sin(math.radians(a)), 86) for a in (0, 60, 120, 180)]


def card_cover(r: Recap, A: Assets):
    c = Card(PAPER)
    c.star(1000, 100, 340, 212, 18, LIME, rot=6)
    c.sunburst(0, H, 170, 400, 8, -86, -38, 24, ORANGE)
    c.label(X0, 150, "Kitty · your year on Telegram" if not r.all_time else "Kitty · your whole Telegram story")
    c.avatar(X0 + 52, 262, 104, A.me, r.me_name)
    c.text(X0 + 128, 254, c.ellipsize(clean(r.me_name), 620, 46, 800), 46, INK, 800)
    if r.username:
        c.text(X0 + 128, 300, f"@{r.username}", 32, GREY, 600)
    if r.all_time:
        first = _first_year(r)
        n = (r.now.year if r.now else first) - first + 1 if first else 1
        big = f"{n} year{'s' if n != 1 else ''}"
    else:
        big = r.label
    size = c.fit(big, CW, 300, 900, 100)
    c.text(X0 - 6, 330 + size * 0.86, big, size, INK, 900)
    c.text(X0 - 6, 330 + size * 0.86 + 250, "recap", 300, INK, 900)
    title, why = r.persona()
    psize = c.fit(title, CW - 84, 46, 800)
    pw = c.measure(title, psize, 800) + 84
    c.rrect((X0, 940, X0 + pw, 1036), 48, BLUE)
    c.text(X0 + 42, 988 + psize * 0.36, title, psize, WHITE, 800)
    if why:
        c.text(X0, 1092, c.ellipsize(clean(why), CW, 34, 600), 34, GREY, 600)
    people, groups = r.counts()
    stats = [(compact(r.sent), "messages"), (f"{people:,}", "people"), (f"{groups:,}", "groups")]
    if r.all_time and r.years:
        stats[2] = (f"{len(r.years)}", "years")
    for i, (v, lab) in enumerate(stats):
        x = X0 + i * 300
        c.text(x, 1200, v, c.fit(v, 280, 86, 900), INK, 900)
        c.label(x, 1246, lab, GREY, 24)
    faces = [(None, A.me, r.me_name)] + [(p.id, A.avatars.get(p.id), p.name) for p in r.people(8)] + \
            [(g.id, A.avatars.get(g.id), g.name) for g in r.groups(6)]
    cx, cy = 722, 1562
    for i, ((dx, dy, d), (_id, img, name)) in enumerate(zip(_CLUSTER, faces)):
        c.avatar(cx + dx, cy + dy, d, img, name, ring=RINGS[i % len(RINGS)])
    c.footer(_foot(r))
    return c


def card_messages(r: Recap, A: Assets):
    if r.sent < 1:
        return None
    c = Card(PAPER)
    c.star(1080, 1900, 360, 228, 16, LIME, rot=4)
    if r.all_time:
        head = f"Since {_first_year(r)} you sent" if r.years else "You sent"
    elif _is_current(r):
        head = "This year you sent"
    else:
        head = f"In {r.label} you sent"
    c.label(X0, 520, head)
    num = f"{r.sent:,}"
    size = c.fit(num, CW, 270, 900)
    c.text(X0 - 6, 520 + 40 + size * 0.74, num, size, INK, 900)
    parts = [("messages, on ", {"w": 700}), (f"{r.active_days():,} days", {"w": 800, "pill": INK})]
    if r.a.forwards:
        parts.append((f"  (+{r.a.forwards:,} forwards)", {"w": 600, "c": GREY}))
    c.rich(X0, 900, parts, 50)
    if r.all_time and r.years:
        ys = sorted(r.years)
        ys = list(range(ys[0], ys[-1] + 1))
        vals = [r.years.get(y, 0) for y in ys]
        labs = [str(y) if len(ys) <= 9 else f"'{y % 100:02d}" for y in ys]
        _bars(c, vals, labs, 990, 1300)
        y, n = r.busiest_year()
        line = [("Biggest year: ", {"w": 500}), (str(y), {"w": 800, "c": BLUE}), (f", {n:,} messages.", {"w": 500})]
    else:
        stub = r.now.month if _is_current(r) else None
        _bars(c, r.a.months, [m[0] for m in MONTHS], 990, 1300, stub_from=stub)
        m = r.busiest_month()
        line = [("Busiest month: ", {"w": 500}), (MONTHS[m], {"w": 800, "c": BLUE}),
                (f", {r.a.months[m]:,} messages.", {"w": 500})]
    c.rich(X0, 1450, line, 46)
    c.para(X0, 1525, f"That's {r.per_day():,.0f} a day on the days you showed up.", 38, CW, GREY, 500)
    c.footer(_foot(r))
    return c


def card_clock(r: Recap, A: Assets):
    if r.sent < 20:
        return None
    c = Card(PAPER)
    h = r.busiest_hour()
    c.label(W / 2, 260, "You text most at", anchor="m")
    c.text(W / 2, 500, hour_label(h), 240 if len(hour_label(h)) <= 4 else 190, BLUE, 900, anchor="m")
    cx, cy, r0 = W / 2, 1050, 150
    peak = max(r.a.hours) or 1
    for hr in range(24):
        a = math.radians(hr * 15 - 90)
        length = 36 + 210 * r.a.hours[hr] / peak
        col = BLUE if hr == h else mix(INK, PAPER, 0.25)
        c.ray(cx + r0 * math.cos(a), cy + r0 * math.sin(a), cx + (r0 + length) * math.cos(a),
              cy + (r0 + length) * math.sin(a), 22, col)
    c.circle(cx, cy, 118, LIME)
    day = r.busiest_weekday()
    c.text(cx, cy + 20, WEEKDAYS[day][:3].upper(), 58, INK, 900, width=110, anchor="m")
    for txt, (dx, dy) in (("12am", (0, -424)), ("6am", (430, 12)), ("noon", (0, 450)), ("6pm", (-430, 12))):
        c.text(cx + dx, cy + dy, txt, 30, GREY, 700, anchor="m")
    c.rich(W / 2, 1610, [("and most on ", {"w": 500}), (f"{WEEKDAYS[day]}s", {"w": 800}), (".", {"w": 500})], 52,
           anchor="m")
    night = r.night_share()
    if night >= 0.12:
        line = f"{night * 100:.0f}% of your messages came after midnight. Certified night owl."
    elif r.early_share() >= 0.1:
        line = f"{r.early_share() * 100:.0f}% before 8am. An early bird."
    else:
        line = f"Only {night * 100:.0f}% after midnight. You actually sleep."
    c.para(W / 2, 1685, line, 36, CW, GREY, 500, anchor="m", max_lines=2)
    c.text(W / 2, 1785, "Addis Ababa time.", 30, GREY, 500, anchor="m")
    c.footer(_foot(r))
    return c


def card_streak(r: Recap, A: Assets):
    days, start = r.streak()
    busy = r.busiest_day()
    if days < 2 or not busy:
        return None
    c = Card(BLUE, ink=WHITE, sub=mix(BLUE, WHITE, 0.62))
    c.sunburst(W + 40, H + 40, 260, 620, 10, 182, 268, 34, mix(BLUE, WHITE, 0.22))
    c.label(X0, 430, "Longest streak")
    c.text(X0 - 10, 790, f"{days:,}", c.fit(f"{days:,}", CW, 380, 900), WHITE, 900)
    c.para(X0, 900, f"days in a row, from {nice_date(start, year=r.all_time)}.", 54, CW, WHITE, 800, max_lines=2)
    c.rrect((X0, 1000, X1, 1360), 52, WHITE)
    c.label(X0 + 44, 1080, "Busiest day", GREY)
    day, n = busy
    when = nice_date(day, year=r.all_time)
    c.text(X0 + 40, 1200, when, c.fit(when, CW - 80, 104, 900), INK, 900)
    c.para(X0 + 44, 1280, f"{n:,} messages in one day. What was going on?", 40, CW - 88, INK, 500, max_lines=2)
    total_days = _days_in_period(r)
    if total_days:
        c.para(X0, 1480, f"You showed up on {r.active_days():,} of {total_days:,} days.", 46, CW, WHITE, 700)
    c.footer(_foot(r))
    return c


def _days_in_period(r: Recap):
    if r.all_time:
        first = r.since()
        if not first or not r.now:
            return None
        return (r.now.date() - datetime.fromisoformat(first).date()).days + 1
    try:
        y = int(r.label)
    except ValueError:
        return None
    end = r.now.date() if _is_current(r) else date(y, 12, 31)
    return (end - date(y, 1, 1)).days + 1


def card_people(r: Recap, A: Assets):
    people = r.people(5)
    if not people:
        return None
    c = Card(PAPER)
    n_people, _ = r.counts()
    c.label(X0, 250, "Your people")
    c.para(X0, 340, f"{n_people:,} people heard from you. These heard the most.", 54, CW, INK, 900, max_lines=2)
    y = 470
    for i, p in enumerate(people):
        c.avatar(X0 + 60, y + 60, 112, A.avatars.get(p.id), p.name, ring=RINGS[i % len(RINGS)], spikes=True)
        c.text(X0 + 160, y + 48, c.ellipsize(clean(p.name), 560, 50, 800), 50, INK, 800)
        duo = p.duo
        if duo and duo.total:
            bits = [f"you sent {duo.me * 100 / duo.total:.0f}%"]
            if duo.streak() >= 3:
                bits.append(f"{duo.streak():,}-day streak")
            sub, big, unit = " · ".join(bits), compact(duo.total), "messages"
        else:
            sub, big, unit = "", compact(p.mine), "from you"
        if sub:
            c.text(X0 + 160, y + 98, c.ellipsize(sub, 560, 32, 600), 32, GREY, 600)
        c.text(X1, y + 66, big, 56, mix(INK, PAPER, 0.15), 900, anchor="r")
        c.label(X1, y + 104, unit, GREY, 20, anchor="r")
        y += 168
    top = people[0]
    duo = top.duo
    lines = []
    if duo:
        st = duo.streak()
        if st >= 2:
            lines.append(f"{st:,} days in a row talking")
        me, them = duo.reply_me(), duo.reply_them()
        if me and them:
            lines.append(f"you reply in {fmt_secs(me)}, they reply in {fmt_secs(them)}")
        first = duo.you_start()
        if first is not None:
            lines.append(f"you start {first * 100:.0f}% of your chats" if first >= 0.5
                         else f"they start {100 - first * 100:.0f}% of your chats")
        if duo.night >= 20:
            lines.append(f"{duo.night:,} messages after midnight")
    if lines:
        top_y = 1350
        c.rrect((X0, top_y, X1, top_y + 150 + 62 * len(lines[:4])), 48, INK)
        c.label(X0 + 44, top_y + 70, "Your #1", LIME)
        c.text(X0 + 44 + c.measure("YOUR #1", 26, 700, 112, 0.26) + 24, top_y + 72,
               c.ellipsize(clean(top.name), 560, 40, 800), 40, WHITE, 800)
        for i, line in enumerate(lines[:4]):
            c.text(X0 + 44, top_y + 140 + i * 62, line, 40, WHITE, 500)
    c.footer(_foot(r))
    return c


def card_groups(r: Recap, A: Assets):
    groups = r.groups(5)
    if not groups:
        return None
    c = Card(ORANGE, ink=INK, sub=mix(ORANGE, INK, 0.55))
    c.star(1050, 150, 230, 150, 14, LIME, rot=10)
    c.label(X0, 250, "Group life")
    gm = r.group_messages()
    num = f"{gm:,}"
    c.text(X0 - 6, 470, num, c.fit(num, CW - 200, 210, 900), INK, 900)
    _, n_groups = r.counts()
    c.para(X0, 560, f"messages in {n_groups:,} group{'s' if n_groups != 1 else ''}.", 52, CW, INK, 800)
    y = 640
    for i, g in enumerate(groups):
        c.rrect((X0, y, X1, y + 150), 40, mix(ORANGE, WHITE, 0.82))
        c.avatar(X0 + 70, y + 75, 92, A.avatars.get(g.id), g.name)
        c.text(X0 + 140, y + 62, c.ellipsize(clean(g.name), 560, 42, 800), 42, INK, 800)
        bits = [f"{g.mine:,} from you"]
        if g.share is not None:
            bits.append(f"{g.share * 100:.0f}% of the chat")
        if g.tagged:
            bits.append(f"tagged you {g.tagged:,}×")
        c.text(X0 + 140, y + 112, c.ellipsize(" · ".join(bits), 640, 30, 600), 30, mix(INK, ORANGE, 0.35), 600)
        if g.share is not None:
            c.rrect((X1 - 150, y + 52, X1 - 40, y + 70), 9, mix(ORANGE, INK, 0.15))
            c.rrect((X1 - 150, y + 52, X1 - 150 + max(18, 110 * min(1, g.share * 2)), y + 70), 9, INK)
        y += 172
    tagged = r.tagged_total()
    if tagged:
        who = ", ".join(clean(n) for _sid, n, _c in r.taggers(3))
        c.para(X0, y + 60, f"People tagged or replied to you {tagged:,} times" + (f", most of all {who}." if who else "."),
               40, CW, INK, 700, max_lines=3)
    c.footer(_foot(r), mix(ORANGE, INK, 0.55))
    return c


def card_words(r: Recap, A: Assets):
    words = r.top_words(10)
    if len(words) < 3:
        return None
    c = Card(LIME, ink=INK, sub=mix(LIME, INK, 0.6))
    c.label(X0, 330, "The words you kept coming back to")
    first = clean(words[0])
    size = c.fit(first, CW - 60, 132, 900)
    bw = c.measure(first, size, 900)
    c.rect((X0, 372, X0 + bw + 36, 372 + size * 1.08), INK)
    c.text(X0 + 18, 372 + size * 0.84, first, size, LIME, 900)
    y = 372 + size * 1.08
    x, line_h, sizes = X0, 0, [104, 96, 88, 82, 76, 70, 66, 62, 58]
    rows, row = [], []
    for w, s in zip(words[1:], sizes):
        w = clean(w)
        s = c.fit(w, CW, s, 900)
        wd = c.measure(w, s, 900)
        if row and x + wd > X1:
            rows.append(row)
            row, x = [], X0
        row.append((w, s, x))
        x += wd + s * 0.32
    if row:
        rows.append(row)
    for row in rows[:4]:
        line_h = max(s for _w, s, _x in row)
        y += line_h * 0.98
        for w, s, x in row:
            c.text(x, y, w, s, INK, 900)
    y += 40
    tags = " ".join(clean(t) for t, _n in r.a.hashtags.most_common(4))
    if tags.strip():
        y += 70
        c.text(X0, y, c.ellipsize(tags, CW, 40, 800), 40, INK, 800)
    facts = []
    if r.a.texts:
        am = r.amharic_share()
        facts.append(f"{am * 100:.0f}% of your messages had Amharic in them." if am >= 0.01
                     else "You wrote almost everything in English.")
        facts.append(f"A message ran {r.avg_chars():.0f} characters on average.")
    y += 90
    y = c.para(X0, y, " ".join(facts), 40, CW, INK, 500, max_lines=3)
    emos = [(e, n) for e, n in r.a.emojis.most_common(8) if A.emoji.get(e) is not None][:5]
    if emos:
        top = min(y + 150, 1560)
        c.label(X0, top, "Your emojis")
        tile = (CW - 4 * 24) / 5
        for i, (e, n) in enumerate(emos):
            x = X0 + i * (tile + 24)
            c.rrect((x, top + 30, x + tile, top + 30 + 190), 36, mix(LIME, WHITE, 0.55))
            _emoji(c, A, e, x + (tile - 92) / 2, top + 54, 92)
            c.text(x + tile / 2, top + 192, compact(n), 34, INK, 800, anchor="m")
    c.footer(_foot(r), mix(LIME, INK, 0.6))
    return c


def card_media(r: Recap, A: Assets):
    mix_rows = r.media_mix()
    if len(mix_rows) < 2:
        return None
    c = Card(PAPER)
    c.label(X0, 400, "What your messages were made of")
    top, bottom = 450, 590
    bar = Image.new("RGB", (CW * SS, int((bottom - top) * SS)), PAPER)
    bd = ImageDraw.Draw(bar)
    x = 0.0
    for label, _n, share in mix_rows:
        w = share * CW * SS
        bd.rectangle((x, 0, x + w + 1, bar.height), fill=MEDIA_COLORS.get(label, SOFT))
        x += w
    mask = Image.new("L", bar.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, bar.width - 1, bar.height - 1), radius=bar.height // 2, fill=255)
    c.im.paste(bar, (X0 * SS, top * SS), mask)
    y = 690
    for label, n, share in mix_rows[:8]:
        c.circle(X0 + 20, y - 18, 20, MEDIA_COLORS.get(label, SOFT))
        c.text(X0 + 62, y, label, 50, INK, 800)
        pct = f"{share * 100:.0f}%" if share >= 0.01 else "<1%"
        c.text(X1, y, pct, 50, INK, 900, anchor="r")
        y += 84
    notes = []
    if r.a.voice >= 60:
        notes.append(f"You recorded {fmt_dur(r.a.voice)} of voice notes.")
    if r.a.rounds >= 60:
        notes.append(f"{fmt_dur(r.a.rounds)} of video messages.")
    doms = [d for d, _n in r.a.domains.most_common(3)]
    if doms:
        notes.append(f"You linked most to {', '.join(doms)}.")
    if r.a.bytes >= 50 << 20:
        notes.append(f"{human_bytes(r.a.bytes)} of photos, videos and files.")
    c.para(X0, y + 60, " ".join(notes), 38, CW, mix(INK, PAPER, 0.25), 500, max_lines=5)
    c.footer(_foot(r))
    return c


def card_reactions(r: Recap, A: Assets):
    got = r.a.reacts
    if got < 5:
        return None
    c = Card(PINK, ink=INK, sub=mix(PINK, INK, 0.55))
    c.label(X0, 330, "People reacted")
    num = f"{got:,}"
    c.text(X0 - 8, 560, num, c.fit(num, CW, 250, 900), INK, 900)
    c.text(X0, 660, "times to your messages. Favourites:", c.fit("times to your messages. Favourites:", CW, 50, 800),
           INK, 800)
    tops = r.a.reactions.most_common(6)
    tile_w, tile_h, gap = (CW - 2 * 28) / 3, 180, 28
    for i, (e, n) in enumerate(tops):
        x = X0 + (i % 3) * (tile_w + gap)
        y = 720 + (i // 3) * (tile_h + gap)
        c.rrect((x, y, x + tile_w, y + tile_h), 44, mix(PINK, WHITE, 0.82))
        if not _emoji(c, A, e, x + (tile_w - 78) / 2, y + 22, 78):
            c.circle(x + tile_w / 2, y + 62, 34, mix(PINK, WHITE, 0.5))
        c.text(x + tile_w / 2, y + 150, compact(n), 38, INK, 800, anchor="m")
    loved = r.a.loved
    if loved:
        y = 720 + ((len(tops) + 2) // 3) * (tile_h + gap) + 30
        c.rrect((X0, y, X1, y + 420), 48, WHITE)
        c.label(X0 + 44, y + 76, "Most loved message", GREY)
        c.para(X0 + 44, y + 150, clean(loved[1], "(a photo or sticker)"), 38, CW - 88, INK, 500, max_lines=4)
        where = clean(r._title(loved[2], ""), "")
        meta = " · ".join(x for x in (nice_date(loved[3], year=r.all_time), where, f"{loved[0]:,} reactions") if x)
        c.text(X0 + 44, y + 380, c.ellipsize(meta, CW - 88, 30, 500), 30, GREY, 500)
    c.footer(_foot(r), mix(PINK, INK, 0.5))
    return c


def card_shoutouts(r: Recap, A: Assets):
    mine = r.shoutouts(3)
    theirs = r.taggers(3)
    if not mine and not theirs:
        return None
    c = Card(PAPER)
    block = sum(40 + 150 * len(rows) + 110 for rows in (mine, theirs) if rows) - 110
    y = 250 + max(0, (1450 - block) / 2)
    for head, rows in (("You shouted out", [(None, clean(n), k) for n, k in mine]),
                       ("And they tagged you", [(sid, clean(n), k) for sid, n, k in theirs])):
        if not rows:
            continue
        c.label(X0, y, head)
        y += 40
        for i, (sid, name, k) in enumerate(rows):
            c.avatar(X0 + 56, y + 70, 104, A.avatars.get(sid) if sid else None, name.lstrip("@"),
                     ring=RINGS[(i + (0 if sid is None else 2)) % len(RINGS)], spikes=True)
            c.text(X0 + 150, y + 66, c.ellipsize(name, CW - 160, 52, 900), 52, INK, 900)
            c.text(X0 + 150, y + 112, f"{k:,} time{'s' if k != 1 else ''}", 32, GREY, 700)
            y += 150
        y += 110
    c.footer(_foot(r))
    return c


def card_channels(r: Recap, A: Assets):
    chans = [(cid, ch) for cid, ch in r.res.channels.items() if ch["posts"]]
    if not chans:
        return None
    posts = sum(ch["posts"] for _cid, ch in chans)
    views = sum(ch["views"] for _cid, ch in chans)
    reacts = sum(ch["reacts"] for _cid, ch in chans)
    c = Card(PAPER)
    c.sunburst(0, H, 170, 340, 8, -86, -40, 22, ORANGE)
    c.label(X0, 520, "Your channel posts were seen")
    num = f"{views:,}"
    c.text(X0 - 6, 760, num, c.fit(num, CW, 230, 900), INK, 900)
    c.text(X0, 850, "times.", 54, INK, 800)
    c.rich(X0, 960, [("A typical post reached ", {"w": 500}), (f"{views // max(1, posts):,}", {"w": 800}),
                     (" people.", {"w": 500})], 44)
    pill = f"{posts:,} posts · {reacts:,} reactions"
    pw = c.measure(pill, 38, 800) + 140
    c.rrect((X0, 1030, X0 + pw, 1140), 55, INK)
    c.circle(X0 + 55, 1085, 40, LIME)
    c.text(X0 + 55, 1098, f"{len(chans)}", 36, INK, 900, anchor="m")
    c.text(X0 + 116, 1098, pill, 38, WHITE, 800)
    best = max((ch["best"] for _cid, ch in chans if ch["best"]), key=lambda b: b[0], default=None)
    if best:
        c.rrect((X0, 1220, X1, 1560), 48, WHITE)
        c.label(X0 + 44, 1294, "Most seen post", GREY)
        c.para(X0 + 44, 1364, clean(best[1], "(a photo or video)"), 36, CW - 88, INK, 500, max_lines=3)
        c.text(X0 + 44, 1520, f"{nice_date(best[2], year=r.all_time)} · {best[0]:,} views", 30, GREY, 500)
    c.footer(_foot(r))
    return c


def card_numbers(r: Recap, A: Assets):
    facts = r.facts()
    if len(facts) < 2:
        return None
    c = Card(INK, ink=WHITE, sub=mix(INK, WHITE, 0.55))
    c.label(X0, 230, "By the numbers", LIME)
    c.text(X0, 330, "The little things.", 72, WHITE, 900)
    tile_w, tile_h, gap = (CW - 24) / 2, 280, 24
    y0 = 400
    for i, (value, label, icon) in enumerate(facts[:6]):
        x = X0 + (i % 2) * (tile_w + gap)
        y = y0 + (i // 2) * (tile_h + gap)
        c.rrect((x, y, x + tile_w, y + tile_h), 40, (34, 34, 36))
        _emoji(c, A, icon, x + tile_w - 96, y + 30, 64)
        c.text(x + 36, y + 120, value, c.fit(value, tile_w - 150, 74, 900), LIME, 900)
        c.para(x + 36, y + 180, clean(label), 30, tile_w - 72, mix(INK, WHITE, 0.78), 500, max_lines=2)
    rows = (min(6, len(facts)) + 1) // 2
    y = y0 + rows * (tile_h + gap) + 20
    first = r.a.first
    if first and y < 1500:
        c.rrect((X0, y, X1, y + 300), 40, LIME)
        when = datetime.fromisoformat(first[0])
        head = "Your very first message" if r.all_time else f"First message of {r.label}"
        c.label(X0 + 40, y + 70, head, mix(LIME, INK, 0.6))
        c.para(X0 + 40, y + 150, f"“{clean(first[1], '(media)')}”", 42, CW - 80, INK, 800, max_lines=2)
        to = clean(r._title(first[2], ""), "")
        meta = f"{nice_date(first[0], year=True)}, {when:%H:%M}" + (f" · to {to}" if to else "")
        c.text(X0 + 40, y + 262, c.ellipsize(meta, CW - 80, 32, 600), 32, mix(LIME, INK, 0.7), 600)
    c.footer(_foot(r))
    return c


CARDS = (card_cover, card_messages, card_clock, card_streak, card_people, card_groups, card_words, card_media,
         card_reactions, card_shoutouts, card_channels, card_numbers)


def needed_emojis(r: Recap) -> list:
    keys = [e for e, _n in r.a.reactions.most_common(6)] + [e for e, _n in r.a.emojis.most_common(8)]
    keys += [icon for _v, _l, icon in r.facts()[:6] if icon]
    seen, out = set(), []
    for k in keys:
        k = emoji_key(k)
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def render_all(r: Recap, assets: Assets, out_dir: str) -> list:
    """Draw every card that has something to show; returns JPEG paths in order."""
    paths = []
    for fn in CARDS:
        card = fn(r, assets)
        if card is None:
            continue
        path = os.path.join(out_dir, f"recap-{len(paths) + 1:02d}-{fn.__name__[5:]}.jpg")
        card.finish().save(path, "JPEG", quality=92, subsampling=0)
        paths.append(path)
        del card
    return paths
