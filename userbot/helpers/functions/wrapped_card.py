# Chat Wrapped: streaming stats + card rendering (pure: no Telegram calls).
#
# Messages are fed newest first (the order Telegram returns them), one at a time,
# and only counters are kept, so memory stays flat whether a run reads 3K or 1M
# messages. One ChatStats covers a chat, one person in a chat, or every chat at
# once (call start_chat() before each chat's messages).
#
#   stats = ChatStats(title="Family", me_id=me.id)
#   stats.start_chat(chat_id, "Family", is_dm=False)
#   for m in newest_first:
#       stats.add(WrappedMsg(sender_id, local_dt, text, kind, reactions, voice_secs), "Biruk")
#   stats.finish()
#   render_overview(stats, "overview.jpg", "· 2026")   # numbers, charts, top words
#   render_awards(stats, "awards.jpg")                 # awards / your people (None if too little data)
#
# Text is drawn with Product Sans; letters it lacks (Amharic) fall back to an
# Ethiopic font when one is installed (fonts-sil-abyssinica in the Docker image).

import glob
import os
import re
from array import array
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache

from PIL import Image, ImageDraw

from .kittycard import FONT_BOLD, FONT_LIGHT, font, gradient

URL_RE = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+", re.I)
# Amharic words are short in letters (each letter is a syllable), so 2+ for Ethiopic, 3+ otherwise
WORD_RE = re.compile(r"[ሀ-፿]{2,}|[^\W\d_ሀ-፿]{3,}", re.U)
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿\U0001F1E6-\U0001F1FF]")
LAUGH_RE = re.compile(
    r"\b(?:a?ha){2,}h*\b|\bhe(?:he)+\b|\blo+l+\b|\blmf?ao+\b|\bxd+\b|😂|🤣|😹|💀|ሃሃ|ሀሀ|ኪኪ|ክክክ", re.I
)
STOPWORDS = set(
    """
the and for are but not you all any can had her was one our out has him his how its may new now old see two
who boy did get got let put say she too use that with have this will your from they know want been good much
some time very when come here just like long make many more only over such take than them then well were what
there their would about which could other into also back after first even because these those where while being
does doing done dont didnt im ive its thats yeah yes okay ok lol haha hahaha hmm umm ill youre theyre cant wont
isnt arent wasnt sure really still think going gonna wanna gotta need why who whom whats should shouldnt
ነው ነበር እና ግን ላይ ውስጥ እኔ አንተ አንቺ እሱ እሷ ይህ ያ ምን አዎ ነኝ ነህ ነሽ ናቸው ደግሞ ደሞ ብቻ ጋር ወደ ስለ ከዛ
ከዚያ ያው እሺ አለ የለም ሁሉ እንዴ እንዴት እንደ ነገር ቆይ እስኪ አሁን ለምን
""".split()
)
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

CONVO_GAP = 3 * 3600  # silence before a message that "starts a conversation"
REPLY_WINDOW = 6 * 3600  # a different person answering within this counts as a reply
DUO_WINDOW = 30 * 60  # back-and-forth between two people
LAUGH_WINDOW = 10 * 60  # a laugh this soon after someone's message is credited to them
BURST_WINDOW = 10 * 60  # same person, messages this close together = one burst
WORDS_CAP = 150_000  # prune the word counter above this many distinct words


@dataclass(slots=True)
class WrappedMsg:
    """What Wrapped needs from one message (the plugin builds it from Telethon's)."""

    sender_id: int
    date: datetime  # local time
    text: str = ""
    kind: str = None  # media kind: photo, video, voice, sticker...
    reactions: tuple = ()  # ((emoticon or "", count), ...)
    voice_secs: int = 0
    laugh: bool = False  # set by ChatStats.add


class Person:
    """Running totals for one sender."""

    __slots__ = ("name", "msgs", "words", "texts", "questions", "media", "voice_secs", "night", "early",
                 "starters", "laughs", "reactions", "burst", "emojis", "gaps")

    def __init__(self, name: str):
        self.name = name
        self.msgs = self.words = self.texts = self.questions = self.media = self.voice_secs = 0
        self.night = self.early = self.starters = self.laughs = self.reactions = self.burst = self.emojis = 0
        self.gaps = array("I")  # seconds this person took to answer someone else


@dataclass
class ChatRow:
    """Running totals for one chat (several rows in every-chat mode)."""

    title: str
    is_dm: bool = False
    partner: int = None  # the other person in a DM
    total: int = 0
    mine: int = 0
    starts: Counter = field(default_factory=Counter)  # who opened conversations here
    gaps: dict = field(default_factory=dict)  # DMs only: sender -> array of reply seconds


@dataclass
class ChatStats:
    title: str = ""
    me_id: int = None
    solo: bool = False  # only one person's messages were read (no replies, awards)
    multi: bool = False  # every chat at once
    total: int = 0
    mine: int = 0
    words_total: int = 0
    chars_total: int = 0
    links: int = 0
    questions: int = 0
    voice_secs: int = 0
    first: datetime = None
    last: datetime = None
    people: dict = field(default_factory=dict)
    chats: dict = field(default_factory=dict)
    hours: list = field(default_factory=lambda: [0] * 24)
    weekdays: list = field(default_factory=lambda: [0] * 7)
    days: Counter = field(default_factory=Counter)
    my_days: Counter = field(default_factory=Counter)
    words: Counter = field(default_factory=Counter)
    emojis: Counter = field(default_factory=Counter)
    media: Counter = field(default_factory=Counter)
    reaction_emojis: Counter = field(default_factory=Counter)
    duos: Counter = field(default_factory=Counter)
    longest: tuple = (0, None)  # (chars, sender)
    loved: tuple = (0, None, "", None, "")  # (reactions, sender, snippet, local date, chat title)
    _chat: ChatRow = None
    _newer: WrappedMsg = None
    _run: list = field(default_factory=lambda: [None, 0, None])  # [sender, length, oldest time]

    # feeding ------------------------------------------------------------
    def start_chat(self, chat_id, title: str, is_dm: bool = False, partner: int = None):
        """Begin a chat; its messages must follow, newest first."""
        self._close_run()
        self._newer = None
        self._chat = self.chats.get(chat_id) or self.chats.setdefault(chat_id, ChatRow(title, is_dm, partner))

    def add(self, m: WrappedMsg, name: str = ""):
        """Count one message. Feed each chat newest first."""
        row = self._chat
        if row is None:
            self.start_chat(0, self.title)
            row = self._chat
        sid = m.sender_id
        p = self.people.get(sid)
        if p is None:
            p = self.people[sid] = Person(name or f"User {str(sid)[-4:]}")
        dt = m.date
        day = dt.date()
        self.total += 1
        row.total += 1
        p.msgs += 1
        if sid == self.me_id:
            self.mine += 1
            row.mine += 1
            self.my_days[day] += 1
        self.hours[dt.hour] += 1
        self.weekdays[dt.weekday()] += 1
        self.days[day] += 1
        if dt.hour < 5:
            p.night += 1
        elif dt.hour < 8:
            p.early += 1
        if self.first is None or dt < self.first:
            self.first = dt
        if self.last is None or dt > self.last:
            self.last = dt
        if m.kind and m.kind != "link":
            self.media[m.kind] += 1
            p.media += 1
        if m.voice_secs:
            p.voice_secs += m.voice_secs
            self.voice_secs += m.voice_secs
        text = m.text
        if text:
            self._text(m, p, text)
        if m.reactions:
            n = sum(c for _e, c in m.reactions)
            p.reactions += n
            for e, c in m.reactions:
                if e:
                    self.reaction_emojis[e] += c
            if n > self.loved[0]:
                snippet = " ".join(text.split())[:240] if text else f"[{m.kind or 'message'}]"
                self.loved = (n, sid, snippet, dt, row.title)
        self._neighbours(m, p, row)
        self._newer = m
        if len(self.words) > WORDS_CAP:
            self.words = Counter(dict(self.words.most_common(WORDS_CAP // 2)))

    def _text(self, m, p, text):
        self.links += len(URL_RE.findall(text))
        clean = URL_RE.sub(" ", text)
        n_words = len(clean.split())
        if n_words:
            p.texts += 1
            p.words += n_words
            self.words_total += n_words
            self.chars_total += len(clean)
        self.words.update(t for t in WORD_RE.findall(clean.lower()) if t not in STOPWORDS)
        ems = EMOJI_RE.findall(text)
        if ems:
            self.emojis.update(ems)
            p.emojis += len(ems)
        if "?" in text or "፧" in text:
            p.questions += 1
            self.questions += 1
        m.laugh = bool(LAUGH_RE.search(text))
        if len(clean) > self.longest[0]:
            self.longest = (len(clean), m.sender_id)

    def _neighbours(self, m, p, row):
        """Replies, conversation starts, duos, laughs and bursts, from the newer neighbour."""
        n = self._newer
        if n is not None:
            gap = (n.date - m.date).total_seconds()
            if gap >= CONVO_GAP:
                self.people[n.sender_id].starters += 1
                row.starts[n.sender_id] += 1
            if n.sender_id != m.sender_id and not self.solo:
                if 0 <= gap <= REPLY_WINDOW:
                    self.people[n.sender_id].gaps.append(int(gap))
                    if row.is_dm:
                        row.gaps.setdefault(n.sender_id, array("I")).append(int(gap))
                if 0 <= gap <= DUO_WINDOW and not row.is_dm:
                    self.duos[(min(m.sender_id, n.sender_id), max(m.sender_id, n.sender_id))] += 1
                if n.laugh and 0 <= gap <= LAUGH_WINDOW:
                    p.laughs += 1  # m's sender made n's sender laugh
        run = self._run
        if run[0] == m.sender_id and run[2] is not None and (run[2] - m.date).total_seconds() <= BURST_WINDOW:
            run[1] += 1
        else:
            self._close_run()
            run[0], run[1] = m.sender_id, 1
        run[2] = m.date

    def _close_run(self):
        sid, length, _t = self._run
        if sid is not None and sid in self.people:
            p = self.people[sid]
            p.burst = max(p.burst, length)
        self._run[:] = [None, 0, None]

    def finish(self):
        """Call once after the last message."""
        self._close_run()
        self._newer = None

    # derived ------------------------------------------------------------
    def name(self, sid) -> str:
        p = self.people.get(sid)
        return p.name if p else f"User {str(sid)[-4:]}"

    def streak(self) -> int:
        days = self.my_days if self.multi and self.my_days else self.days
        best = cur = 0
        prev = None
        for d in sorted(days):
            cur = cur + 1 if prev and d - prev == timedelta(days=1) else 1
            best = max(best, cur)
            prev = d
        return best

    def busiest_hour(self) -> int:
        return max(range(24), key=lambda h: self.hours[h])

    def busiest_day(self):
        return self.days.most_common(1)[0] if self.days else (None, 0)

    def night_share(self) -> float:
        return sum(self.hours[0:5]) / self.total if self.total else 0

    def median_reply(self, min_n: int = 5) -> dict:
        """{sender: median seconds to answer} for people with at least min_n replies."""
        return {sid: _median(p.gaps) for sid, p in self.people.items() if len(p.gaps) >= min_n}

    def active_chats(self) -> int:
        return sum(1 for r in self.chats.values() if r.total)

    def timeline(self):
        """([(bucket start date, count)], unit): days, weeks or months depending on the span."""
        if not self.days:
            return [], "day"
        start, end = min(self.days), max(self.days)
        span = (end - start).days + 1
        if span <= 45:
            unit, key = "day", (lambda d: d)
        elif span <= 400:
            unit, key = "week", (lambda d: d - timedelta(days=d.weekday()))
        else:
            unit, key = "month", (lambda d: date(d.year, d.month, 1))
        counts = Counter()
        for d, n in self.days.items():
            counts[key(d)] += n
        out, cur = [], key(start)
        while cur <= end:
            out.append((cur, counts.get(cur, 0)))
            if unit == "day":
                cur += timedelta(days=1)
            elif unit == "week":
                cur += timedelta(days=7)
            else:
                cur = date(cur.year + cur.month // 12, cur.month % 12 + 1, 1)
        return out, unit

    def award_pool(self) -> dict:
        """People who can win awards: regulars of the chat, or (every chat) you and your DM partners."""
        if self.solo:
            return {}
        if self.multi:
            ids = {r.partner for r in self.chats.values() if r.is_dm and r.partner and r.total >= 30}
            if self.me_id in self.people:
                ids.add(self.me_id)
        else:
            floor = max(10, int(self.total * 0.015))
            ids = {sid for sid, p in self.people.items() if p.msgs >= floor}
        return {sid: self.people[sid] for sid in ids if sid in self.people}

    def awards(self) -> list:
        """[(title, winner sender, detail)]: at most 10, only ones with enough data behind them."""
        pool = self.award_pool()
        if len(pool) < 2:
            return []
        med = {sid: _median(p.gaps) for sid, p in pool.items() if len(p.gaps) >= 5}
        out = []

        def best(title, value, ok, detail, low=False):
            cands = [(value(p), sid) for sid, p in pool.items() if ok(p)]
            if cands:
                v, sid = (min if low else max)(cands, key=lambda t: t[0])
                out.append((title, sid, detail(v)))

        if len(med) >= 2:
            fast = min(med, key=med.get)
            out.append(("Fastest replier", fast, f"answers in {fmt_secs(med[fast])} (median)"))
            slow = max(med, key=med.get)
            if len(med) >= 3 and med[slow] >= max(2 * med[fast], 120):
                out.append(("The Ghost", slow, f"takes {fmt_secs(med[slow])} to answer"))
        best("Night Owl", lambda p: p.night / p.msgs, lambda p: p.night >= 5, lambda v: f"{v * 100:.0f}% of messages after midnight")
        best("Early Bird", lambda p: p.early / p.msgs, lambda p: p.early >= 5, lambda v: f"{v * 100:.0f}% of messages before 8 AM")
        best("Conversation Starter", lambda p: p.starters, lambda p: p.starters >= 3, lambda v: f"opened {v:,} conversations")
        best("Comedian", lambda p: p.laughs, lambda p: p.laughs >= 3, lambda v: f"made people laugh {v:,} times")
        best("Double Texter", lambda p: p.burst, lambda p: p.burst >= 4, lambda v: f"{v:,} messages in a row")
        best("Novelist", lambda p: p.words / p.texts, lambda p: p.texts >= 20, lambda v: f"{v:.0f} words per message")
        best("Curious Mind", lambda p: p.questions / p.msgs, lambda p: p.questions >= 5, lambda v: f"asks something in {v * 100:.0f}% of messages")
        best("Voice Note Star", lambda p: p.voice_secs, lambda p: p.voice_secs >= 60, lambda v: f"{fmt_dur(v)} of voice notes")
        best("Media Machine", lambda p: p.media, lambda p: p.media >= 10, lambda v: f"{v:,} photos, videos and stickers")
        best("Crowd Favourite", lambda p: p.reactions, lambda p: p.reactions >= 5, lambda v: f"{v:,} reactions received")
        best("Emoji Royalty", lambda p: p.emojis / p.msgs, lambda p: p.emojis >= 10, lambda v: f"{v:.1f} emoji per message")
        return out[:10]

    def best_duo(self):
        """((sender a, sender b), back-and-forths) or None."""
        if not self.duos:
            return None
        pair, n = self.duos.most_common(1)[0]
        return (pair, n) if n >= 10 else None

    def dm_rows(self, limit: int = 6) -> list:
        """Your busiest DMs: dicts with name, total, who opens conversations, reply speeds."""
        rows = [r for r in self.chats.values() if r.is_dm and r.partner and r.total >= 10]
        rows.sort(key=lambda r: r.total, reverse=True)
        out = []
        for r in rows[:limit]:
            them, me = r.starts.get(r.partner, 0), r.starts.get(self.me_id, 0)
            g_them, g_me = r.gaps.get(r.partner), r.gaps.get(self.me_id)
            out.append({
                "name": self.people[r.partner].name if r.partner in self.people else r.title,
                "total": r.total,
                "mine": r.mine,
                "they_start": them / (them + me) if them + me >= 3 else None,
                "they_reply": _median(g_them) if g_them and len(g_them) >= 5 else None,
                "you_reply": _median(g_me) if g_me and len(g_me) >= 5 else None,
            })
        return out


def _median(values):
    vals = sorted(values)
    return vals[len(vals) // 2] if vals else None


def fmt_secs(s: float) -> str:
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h {s % 3600 // 60}m"


def fmt_dur(s: float) -> str:
    """Total duration: '45s', '12m', '3h 05m'."""
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def compact(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}K"
    if n >= 1000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "K"
    return str(n)


# ─────────────────────────────── ranges ───────────────────────────────

MAX_MESSAGES = 1_000_000  # hard cap for one run
DEFAULT_LIMIT = 5000
FIRST_YEAR = 2013  # Telegram's launch
_ALL_FLAGS = ("-all", "--all", "-a", "all", "everywhere", "-everywhere", "global", "-g")
_FULL_WORDS = ("full", "ever", "alltime", "all-time", "history", "forever")
_UNIT_DAYS = {"d": 1, "w": 7, "m": 30, "y": 365}
_UNIT_NAMES = {"d": "day", "w": "week", "m": "month", "y": "year"}


@dataclass
class Scope:
    """What one .wrapped run reads."""

    limit: int = DEFAULT_LIMIT  # max messages read (in every-chat mode: in total)
    since: datetime = None  # oldest message time (local), or None
    until: datetime = None  # newest message time, exclusive (local), or None for now
    label: str = ""
    every_chat: bool = False
    error: str = None


def parse_scope(arg: str, now: datetime) -> Scope:
    """'.wrapped' arguments -> Scope. now must be timezone-aware local time."""
    every, rng = False, []
    for tok in (arg or "").lower().split():
        if tok in _ALL_FLAGS:
            every = True
        else:
            rng.append(tok)
    if len(rng) > 1:
        return Scope(error=f"Give one range, not {len(rng)}: {' '.join(rng)}")
    r = rng[0] if rng else ""
    jan1 = lambda y: now.replace(year=y, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    if not r:
        if every:
            return Scope(MAX_MESSAGES, jan1(now.year), None, str(now.year), True)
        return Scope(DEFAULT_LIMIT, None, None, f"last {compact(DEFAULT_LIMIT)} messages")
    if r in _FULL_WORDS:
        return Scope(MAX_MESSAGES, None, None, "all time", every)
    m = re.fullmatch(r"(\d+)(k?)", r)
    if m:
        n = int(m.group(1))
        if not m.group(2) and len(r) == 4 and FIRST_YEAR <= n <= now.year:
            return Scope(MAX_MESSAGES, jan1(n), jan1(n + 1) if n < now.year else None, str(n), every)
        n = n * 1000 if m.group(2) else n
        n = max(100, min(n, MAX_MESSAGES))
        return Scope(n, None, None, f"last {compact(n)} messages", every)
    m = re.fullmatch(r"(\d+)([dwmy])", r)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if n < 1:
            return Scope(error="The period must be at least 1.")
        days = min(n * _UNIT_DAYS[unit], 365 * 15)
        name = _UNIT_NAMES[unit] + ("s" if n > 1 else "")
        return Scope(MAX_MESSAGES, now - timedelta(days=days), None, f"last {n} {name}", every)
    if r in ("year", "thisyear"):
        return Scope(MAX_MESSAGES, jan1(now.year), None, str(now.year), every)
    if r in ("month", "thismonth"):
        return Scope(MAX_MESSAGES, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0), None,
                     f"{now:%B %Y}", every)
    if r == "week":
        return Scope(MAX_MESSAGES, now - timedelta(days=7), None, "last 7 days", every)
    if r == "today":
        return Scope(MAX_MESSAGES, now.replace(hour=0, minute=0, second=0, microsecond=0), None, "today", every)
    return Scope(error=f"Unknown range: {r}")


# ─────────────────────────────── text ───────────────────────────────

W = 1080
PAD = 60
ACCENTS = [(255, 107, 129), (255, 184, 76), (94, 234, 212), (129, 140, 248), (244, 114, 182), (163, 230, 53)]
WHITE = (255, 255, 255)
DIM = (190, 196, 230)
BAR = (129, 140, 248)
INK = (20, 18, 48)
_FALLBACKS = (
    "/usr/share/fonts/truetype/abyssinica/AbyssinicaSIL-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Regular.ttf",
)


@lru_cache(maxsize=1)
def fallback_font_path():
    """An installed font with Ethiopic letters, or None."""
    for path in _FALLBACKS:
        if os.path.exists(path):
            return path
    hits = []
    for pat in ("/usr/share/fonts/**/*Ethiopic*.[ot]tf", "/usr/share/fonts/**/*Abyssinica*.[ot]tf"):
        hits += glob.glob(pat, recursive=True)
    hits.sort(key=lambda p: ("Serif" in p, "[" in p, p))  # prefer sans, static fonts
    return hits[0] if hits else None


@lru_cache(maxsize=8)
def _glyphs(path) -> frozenset:
    if not path:
        return frozenset()
    try:
        from fontTools.ttLib import TTFont

        return frozenset(TTFont(path, lazy=True).getBestCmap().keys())
    except Exception:
        return frozenset(range(32, 0x250))


@lru_cache(maxsize=64)
def _font(path, size):
    return font(path, size)


def _runs(text: str, primary: str) -> list:
    """Split text into [(chunk, font path)] so each chunk uses a font that has its letters."""
    fb = fallback_font_path()
    has_p, has_f = _glyphs(primary), _glyphs(fb)
    runs, cur, cur_path = [], "", None
    for ch in text:
        if ch == " ":
            path = cur_path or primary
        elif ord(ch) in has_p:
            path = primary
        elif ord(ch) in has_f:
            path = fb
        else:
            continue  # emoji and other letters no font here can draw
        if path != cur_path and cur:
            runs.append((cur, cur_path))
            cur = ""
        cur_path = path
        cur += ch
    if cur:
        runs.append((cur, cur_path))
    return runs


def drawable(text: str, bold: bool = True) -> str:
    """The part of text the card can draw (no emoji), spaces tidied."""
    return "".join(c for c, _p in _runs(" ".join(str(text or "").split()), FONT_BOLD if bold else FONT_LIGHT)).strip()


# ─────────────────────────────── canvas ───────────────────────────────


def _background(h, top, bottom) -> Image.Image:
    """Diagonal gradient, drawn at 1/8 size and enlarged (full size would need ~200 MB for a tall card)."""
    small = gradient((W // 8, max(h // 8, 2)), top, bottom)
    return small.resize((W, h), Image.BICUBIC)


class _Canvas:
    def __init__(self, h, top=(20, 18, 48), bottom=(88, 28, 135)):
        self.img = _background(h, top, bottom).convert("RGBA")
        self.draw = ImageDraw.Draw(self.img)
        self.h = h

    def panel(self, box, alpha=34, radius=28):
        x0, y0, x1, y1 = (int(v) for v in box)
        tile = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
        ImageDraw.Draw(tile).rounded_rectangle((0, 0, x1 - x0 - 1, y1 - y0 - 1), radius=radius, fill=(255, 255, 255, alpha))
        self.img.alpha_composite(tile, dest=(x0, y0))
        self.draw = ImageDraw.Draw(self.img)

    def _width(self, runs, size) -> float:
        return sum(self.draw.textlength(chunk, font=_font(path, size)) for chunk, path in runs)

    def width(self, txt, size, bold=True) -> float:
        return self._width(_runs(" ".join(str(txt or "").split()), FONT_BOLD if bold else FONT_LIGHT), size)

    def text(self, xy, txt, size, bold=True, fill=WHITE, anchor="la", max_w=None) -> float:
        """Draw one line (Amharic via the fallback font); anchor 'la' / 'ra' / 'ma'. Returns its width."""
        primary = FONT_BOLD if bold else FONT_LIGHT
        line = " ".join(str(txt or "").split())
        runs = _runs(line, primary)
        width = self._width(runs, size)
        if max_w and width > max_w:
            dots = "…" if ord("…") in _glyphs(primary) else "..."
            chars = "".join(c for c, _p in runs)
            lo, hi = 0, len(chars)
            while lo < hi:  # longest prefix that fits with the dots
                mid = (lo + hi + 1) // 2
                if self._width(_runs(chars[:mid].rstrip() + dots, primary), size) <= max_w:
                    lo = mid
                else:
                    hi = mid - 1
            runs = _runs(chars[:lo].rstrip() + dots, primary)
            width = self._width(runs, size)
        x, y = xy
        if anchor[0] == "r":
            x -= width
        elif anchor[0] == "m":
            x -= width / 2
        base = y + _font(primary, size).getmetrics()[0]
        for chunk, path in runs:
            fnt = _font(path, size)
            self.draw.text((x, base), chunk, font=fnt, fill=fill, anchor="ls")
            x += self.draw.textlength(chunk, font=fnt)
        return width

    def wrap(self, txt, size, max_w, max_lines, bold=False) -> list:
        words, lines, cur = drawable(txt, bold).split(), [], ""
        for word in words:
            trial = f"{cur} {word}".strip()
            if self.width(trial, size, bold) <= max_w:
                cur = trial
                continue
            if cur:
                lines.append(cur)
            cur = word
            if len(lines) == max_lines:
                break
        if cur and len(lines) < max_lines:
            lines.append(cur)
        if len(lines) == max_lines and len(" ".join(lines)) < len(" ".join(words)):
            lines[-1] = lines[-1].rstrip(".,") + " …"
        return lines

    def save(self, height, out_path):
        h = min(self.h, int(height))
        self.img.crop((0, 0, W, h)).convert("RGB").save(out_path, "JPEG", quality=92)
        return out_path


def _header(c, kicker, title, sub, color) -> int:
    y = PAD
    c.text((PAD, y), kicker, 34, fill=color)
    y += 52
    c.text((PAD, y), title or "This chat", 72, max_w=W - 2 * PAD)
    y += 92
    if sub:
        c.text((PAD, y), sub, 30, bold=False, fill=DIM, max_w=W - 2 * PAD)
        y += 70
    return y


def _footer(c, y) -> int:
    c.text((W // 2, y + 10), "made with KittyUserbot", 26, bold=False, fill=DIM, anchor="ma")
    return y + 70


def _span(stats) -> str:
    if not stats.first:
        return ""
    if stats.first.date() == stats.last.date():
        return f"{stats.first:%d %b %Y}"
    return f"{stats.first:%d %b %Y} – {stats.last:%d %b %Y}"


def _bucket_label(d: date, unit: str) -> str:
    return f"{d:%b %Y}" if unit == "month" else f"{d:%d %b}"


# ─────────────────────────────── overview card ───────────────────────────────


def overview_tiles(stats) -> list:
    bh, bd = stats.busiest_hour(), stats.busiest_day()
    if stats.multi:
        return [
            (compact(stats.total), "messages"),
            (compact(stats.mine), "sent by you"),
            (str(stats.active_chats()), "chats"),
            (str(len(stats.my_days) or len(stats.days)), "days you texted"),
            (f"{stats.streak()}d", "your longest streak"),
            (f"{bh:02d}:00", "peak hour"),
        ]
    return [
        (compact(stats.total), "messages"),
        (compact(stats.words_total), "words"),
        (str(len(stats.days)), "active days"),
        (f"{stats.streak()}d", "longest streak"),
        (f"{bh:02d}:00", "peak hour"),
        (f"{bd[0]:%d %b}" if bd[0] else "-", f"busiest day · {compact(bd[1])}"),
    ]


def top_rows(stats) -> tuple:
    """(panel title, [(label, value text, number)])."""
    if stats.multi:
        rows = sorted((r for r in stats.chats.values() if r.total), key=lambda r: r.total, reverse=True)[:6]
        return "Top chats", [(r.title, f"{compact(r.total)} · you {r.mine * 100 / r.total:.0f}%", r.total) for r in rows]
    if stats.solo:
        return "", []
    top = sorted(stats.people.items(), key=lambda kv: kv[1].msgs, reverse=True)[:5]
    return "Top talkers", [(p.name, f"{compact(p.msgs)} · {p.msgs * 100 / stats.total:.0f}%", p.msgs) for _s, p in top]


def fun_facts(stats) -> list:
    facts = []
    night = stats.night_share()
    if night >= 0.08:
        facts.append(f"Night owls: {night * 100:.0f}% of messages sent 00:00-05:00")
    replies = stats.median_reply()
    if len(replies) >= 2 and not stats.multi:
        fast = min(replies, key=replies.get)
        facts.append(f"Fastest replier: {stats.name(fast)} (median {fmt_secs(replies[fast])})")
    if stats.voice_secs >= 60:
        facts.append(f"Voice notes: {fmt_dur(stats.voice_secs)} of talking")
    if stats.media:
        kind, n = stats.media.most_common(1)[0]
        facts.append(f"Favourite media: {kind} x{n:,}")
    total_reactions = sum(stats.reaction_emojis.values())
    if total_reactions:
        facts.append(f"Reactions: {total_reactions:,}")
    if stats.questions:
        facts.append(f"Questions asked: {stats.questions:,}")
    if stats.longest[1] is not None:
        facts.append(f"Longest message: {compact(stats.longest[0])} chars by {stats.name(stats.longest[1])}")
    if stats.links:
        facts.append(f"Links shared: {stats.links:,}")
    return facts[:5]


def render_overview(stats: ChatStats, out_path: str, subtitle: str = "") -> str:
    c = _Canvas(4000)
    kicker = "TELEGRAM WRAPPED" if stats.multi else "CHAT WRAPPED"
    y = _header(c, kicker, stats.title, f"{_span(stats)}   {subtitle}".strip(), ACCENTS[1])

    tw, th, gap = (W - 2 * PAD - 2 * 24) // 3, 170, 24
    for i, (big, small) in enumerate(overview_tiles(stats)):
        x0, y0 = PAD + (i % 3) * (tw + gap), y + (i // 3) * (th + gap)
        c.panel((x0, y0, x0 + tw, y0 + th))
        c.text((x0 + 28, y0 + 30), big, 62, fill=ACCENTS[i % len(ACCENTS)], max_w=tw - 40)
        c.text((x0 + 28, y0 + 112), small, 28, bold=False, fill=DIM, max_w=tw - 40)
    y += 2 * th + gap + 50

    title, rows = top_rows(stats)
    if rows:
        box_h = 90 + 78 * len(rows)
        c.panel((PAD, y, W - PAD, y + box_h))
        c.text((PAD + 32, y + 28), title, 38)
        yy, peak = y + 92, rows[0][2] or 1
        for i, (label, value, n) in enumerate(rows):
            bar_w = int((W - 2 * PAD - 64) * n / peak)
            c.draw.rounded_rectangle((PAD + 32, yy + 40, PAD + 32 + max(bar_w, 14), yy + 58), radius=9, fill=ACCENTS[i % len(ACCENTS)])
            c.text((PAD + 32, yy), label, 32, max_w=W - 2 * PAD - 330)
            c.text((W - PAD - 32, yy), value, 30, bold=False, fill=DIM, anchor="ra")
            yy += 78
        y += box_h + 36

    y = _timeline_panel(c, y, stats)
    y = _hours_panel(c, y, stats)
    y = _week_words_panel(c, y, stats)

    facts = fun_facts(stats)
    if facts:
        c.panel((PAD, y, W - PAD, y + 70 + 52 * len(facts)))
        yy = y + 30
        for i, f in enumerate(facts):
            c.draw.ellipse((PAD + 34, yy + 12, PAD + 50, yy + 28), fill=ACCENTS[i % len(ACCENTS)])
            c.text((PAD + 68, yy), f, 30, bold=False, max_w=W - 2 * PAD - 100)
            yy += 52
        y += 70 + 52 * len(facts) + 30
    return c.save(_footer(c, y), out_path)


def _timeline_panel(c, y, stats) -> int:
    buckets, unit = stats.timeline()
    if len(buckets) < 2:
        return y
    c.panel((PAD, y, W - PAD, y + 320))
    c.text((PAD + 32, y + 28), "Timeline", 38)
    peak_d, peak_n = max(buckets, key=lambda b: b[1])
    c.text((W - PAD - 32, y + 36), f"busiest {unit}: {_bucket_label(peak_d, unit)} · {compact(peak_n)}", 26,
           bold=False, fill=DIM, anchor="ra")
    top, bot = y + 100, y + 258
    slot = (W - 2 * PAD - 64) / len(buckets)
    pad = 2 if slot >= 6 else 0
    for i, (d, n) in enumerate(buckets):
        x0 = PAD + 32 + i * slot
        h = int((bot - top) * n / (peak_n or 1))
        color = ACCENTS[0] if d == peak_d else BAR
        if n:
            c.draw.rectangle((x0 + pad, bot - max(h, 3), x0 + max(slot - pad, 1), bot), fill=color)
    c.text((PAD + 32, bot + 12), _bucket_label(buckets[0][0], unit), 22, bold=False, fill=DIM)
    c.text((W - PAD - 32, bot + 12), _bucket_label(buckets[-1][0], unit), 22, bold=False, fill=DIM, anchor="ra")
    return y + 356


def _hours_panel(c, y, stats) -> int:
    c.panel((PAD, y, W - PAD, y + 300))
    c.text((PAD + 32, y + 28), "When you talk", 38)
    top, bot = y + 100, y + 250
    peak = max(stats.hours) or 1
    bh = stats.busiest_hour()
    slot = (W - 2 * PAD - 64) / 24
    for h in range(24):
        x0 = PAD + 32 + h * slot
        px = int((bot - top) * stats.hours[h] / peak)
        c.draw.rounded_rectangle((x0 + 3, bot - max(px, 4), x0 + slot - 3, bot), radius=5,
                                 fill=ACCENTS[1] if h == bh else BAR)
        if h % 6 == 0:
            c.text((x0 + slot / 2, bot + 10), f"{h:02d}", 22, bold=False, fill=DIM, anchor="ma")
    return y + 336


def _week_words_panel(c, y, stats) -> int:
    half = (W - 2 * PAD - 24) // 2
    c.panel((PAD, y, PAD + half, y + 330))
    c.text((PAD + 32, y + 28), "Week", 38)
    peak = max(stats.weekdays) or 1
    busiest = max(range(7), key=lambda d: stats.weekdays[d])
    for d in range(7):
        yy = y + 96 + d * 32
        c.text((PAD + 32, yy), WEEKDAYS[d], 24, bold=False, fill=DIM)
        bw = int((half - 140) * stats.weekdays[d] / peak)
        c.draw.rounded_rectangle((PAD + 100, yy + 6, PAD + 100 + max(bw, 8), yy + 24), radius=8,
                                 fill=ACCENTS[0] if d == busiest else ACCENTS[2])

    x1 = PAD + half + 24
    c.panel((x1, y, W - PAD, y + 330))
    c.text((x1 + 32, y + 28), "Top words", 38)
    yy, xx = y + 100, x1 + 32
    shown = 0
    for word, _n in stats.words.most_common(80):
        if shown == 9:
            break
        if drawable(word) != word:
            continue  # skip words the fonts can't draw fully
        wpx = c.width(word, 28) + 36
        if xx + wpx > W - PAD - 24:
            xx, yy = x1 + 32, yy + 58
            if yy > y + 280:
                break
        c.draw.rounded_rectangle((xx, yy, xx + wpx, yy + 46), radius=23, fill=ACCENTS[shown % len(ACCENTS)])
        c.text((xx + 18, yy + 6), word, 28, fill=INK)
        xx += wpx + 12
        shown += 1
    return y + 366


# ─────────────────────────────── awards card ───────────────────────────────


def render_awards(stats: ChatStats, out_path: str, subtitle: str = ""):
    """Awards (and, for every chat, your busiest DMs). None when there isn't enough to show."""
    awards = stats.awards()
    people = stats.dm_rows() if stats.multi else []
    duo = None if stats.multi else stats.best_duo()
    loved = stats.loved if stats.loved[0] >= 3 else None
    if len(awards) < 2 and not people:
        return None
    c = _Canvas(4400, top=(12, 20, 44), bottom=(22, 78, 99))
    kicker = "YOUR PEOPLE & AWARDS" if stats.multi else "THE AWARDS"
    y = _header(c, kicker, stats.title, f"{_span(stats)}   {subtitle}".strip(), ACCENTS[2])

    if awards:
        tw, th, gap = (W - 2 * PAD - 24) // 2, 196, 24
        for i, (title, sid, detail) in enumerate(awards):
            x0, y0 = PAD + (i % 2) * (tw + gap), y + (i // 2) * (th + gap)
            c.panel((x0, y0, x0 + tw, y0 + th))
            c.text((x0 + 28, y0 + 26), title.upper(), 26, fill=ACCENTS[i % len(ACCENTS)], max_w=tw - 48)
            c.text((x0 + 28, y0 + 70), stats.name(sid), 44, max_w=tw - 48)
            c.text((x0 + 28, y0 + 136), detail, 26, bold=False, fill=DIM, max_w=tw - 48)
        y += ((len(awards) + 1) // 2) * (th + gap) + 26

    if people:
        box_h = 96 + 104 * len(people)
        c.panel((PAD, y, W - PAD, y + box_h))
        c.text((PAD + 32, y + 28), "Your people", 38)
        yy = y + 96
        for i, row in enumerate(people):
            c.draw.ellipse((PAD + 34, yy + 14, PAD + 52, yy + 32), fill=ACCENTS[i % len(ACCENTS)])
            c.text((PAD + 70, yy), row["name"], 34, max_w=W - 2 * PAD - 360)
            c.text((W - PAD - 32, yy + 4), f"{compact(row['total'])} msgs · you {row['mine'] * 100 / row['total']:.0f}%",
                   28, bold=False, fill=DIM, anchor="ra")
            bits = []
            if row["they_start"] is not None:
                bits.append(f"they start {row['they_start'] * 100:.0f}% of chats")
            if row["they_reply"] is not None:
                bits.append(f"they answer in {fmt_secs(row['they_reply'])}")
            if row["you_reply"] is not None:
                bits.append(f"you in {fmt_secs(row['you_reply'])}")
            c.text((PAD + 70, yy + 50), " · ".join(bits) or "not enough back-and-forth yet", 26, bold=False,
                   fill=DIM, max_w=W - 2 * PAD - 110)
            yy += 104
        y += box_h + 36

    if duo:
        (a, b), n = duo
        c.panel((PAD, y, W - PAD, y + 196))
        c.text((PAD + 32, y + 28), "BEST DUO", 26, fill=ACCENTS[4])
        c.text((PAD + 32, y + 70), f"{stats.name(a)} & {stats.name(b)}", 46, max_w=W - 2 * PAD - 64)
        c.text((PAD + 32, y + 136), f"{n:,} back-and-forths", 26, bold=False, fill=DIM)
        y += 196 + 36

    if loved:
        n, sid, snippet, when, chat = loved
        lines = c.wrap(snippet, 32, W - 2 * PAD - 64, 4) or [snippet[:60]]
        box_h = 150 + 46 * len(lines)
        c.panel((PAD, y, W - PAD, y + box_h))
        c.text((PAD + 32, y + 28), "MOST LOVED MESSAGE", 26, fill=ACCENTS[0])
        yy = y + 72
        for line in lines:
            c.text((PAD + 32, yy), line, 32, bold=False)
            yy += 46
        where = f" · {chat}" if stats.multi and chat and chat != stats.name(sid) else ""
        c.text((PAD + 32, yy + 14), f"{stats.name(sid)} · {n:,} reactions · {when:%d %b %Y}{where}", 26,
               bold=False, fill=DIM, max_w=W - 2 * PAD - 64)
        y += box_h + 36
    return c.save(_footer(c, y), out_path)
