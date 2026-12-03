# Account recap: what YOU did on Telegram in a year (or ever), as small mergeable counters.
# Pure Python, no Telegram code; the plugin (plugins/recap.py) feeds it.
#
#   year = YearResult(2026)
#   year.agg.add(Mine(...))             every message you sent to a person or a group
#   year.bots[bot_id] += 1              ... to a bot;  year.saved += 1  ... to Saved Messages
#   scan = DuoScan(chat_id, {2026: year}); scan.feed(is_me, date)  (newest first) for your top DMs
#   blob = year.to_json(); YearResult.from_json(blob)   closed years are cached, they never change
#   total = merge_years([...])          all-time = the years added up
#   r = Recap(total, label="2026", ...) every number the cards show (persona, streak, people, ...)
#
# Only counters are kept (and the top few hundred words), so memory stays flat for
# millions of messages, and a cached year is a few dozen KB of JSON.

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlsplit

from .wrapped_card import CONVO_GAP, LAUGH_RE, REPLY_WINDOW, STOPWORDS, WORD_RE, fmt_dur, fmt_secs

VERSION = 1
WORDS_CAP = 60_000  # distinct words kept per year before pruning (a year of all-time reads stays small)
MONTHS = "January February March April May June July August September October November December".split()
WEEKDAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
_KEEP = {"words": 400, "emojis": 60, "hashtags": 40, "domains": 40, "mentions": 40, "stickers": 30, "fwd": 40,
         "reactions": 40, "kinds": 30}

EMOJI_SEQ_RE = re.compile(
    "[\U0001F1E6-\U0001F1FF]{2}"
    "|[\U0001F300-\U0001FAFF☀-➿⬅-⬇⬛⬜⭐⭕‼⁉⌚⌛"
    "⏩-⏳⏸-⏺▶◀⤴⤵〰〽]"
    "️?[\U0001F3FB-\U0001F3FF]?(?:‍[\U0001F300-\U0001FAFF☀-➿⭐⭕]️?[\U0001F3FB-\U0001F3FF]?)*"
)
THANKS_RE = re.compile(r"\bthank(?:s|s?\s+you|u)?\b|\bth(?:a)?nx\b|\btnx\b|\btysm\b|\bty\b|አመሰግና|እናመሰግና|ይስጥልኝ", re.I)
SORRY_RE = re.compile(r"\bsorry\b|\bsry\b|\bmy bad\b|\bapologi[sz]e|ይቅርታ", re.I)
LOVE_RE = re.compile(r"\blove\b|\bluv\b|\bmiss (?:you|u|ya)\b|❤|😍|🥰|😘|💕|💖|ፍቅር|እወድሻለሁ|እወድሃለሁ|ናፈቅ|ናፍቄ", re.I)
AMHARIC_RE = re.compile("[ሀ-፿]")
URL_RE = re.compile(r"https?://\S+|www\.\S+|\b\S+\.(?:com|org|net|io|me|et|dev|app|ai|co|xyz|ly)\b\S*", re.I)
MENTION_RE = re.compile(r"@\w+")
HASHTAG_RE = re.compile(r"(?<![\w#])#(\w{2,40})")
GAP_STEP, GAP_MIN, GAP_BUCKETS = 1.35, 5, 29  # reply gaps: log buckets from 5 s to ~6 h

# What the media card shows, in order: (kinds, label)
MEDIA_GROUPS = (
    (("text",), "Just words"),
    (("photo",), "Photos"),
    (("sticker",), "Stickers"),
    (("voice",), "Voice notes"),
    (("video",), "Videos"),
    (("round",), "Video messages"),
    (("gif",), "GIFs"),
    (("link",), "Links"),
    (("document", "audio"), "Files & music"),
    (("poll", "location", "contact", "dice", "game", "story", "giveaway", "other"), "Polls, places & more"),
)


def emoji_key(e: str) -> str:
    """One spelling per emoji (no variation selector), so ❤ and ❤️ count together."""
    return e.replace("️", "")


def domain_of(url: str) -> str:
    url = url.strip()
    if "://" not in url:
        url = "http://" + url
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def snippet(text: str, n: int = 220) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


@dataclass(slots=True)
class Mine:
    """One message you sent, reduced to what the recap needs."""

    date: datetime  # local time
    chat: int
    text: str = ""
    kind: str = None  # kittychat.media_kind(): photo, voice, link, ... or None for plain text
    size: int = 0  # media bytes
    secs: int = 0  # voice / video length
    reactions: tuple = ()  # ((emoji, count), ...) people put on it
    fwd: str = None  # forwarded from (a name)
    edited: bool = False
    reply: bool = False
    domains: tuple = ()
    mentions: tuple = ()  # people you tagged, as shown
    sticker: str = ""  # the sticker's emoji


class Agg:
    """Counters over your own messages for one period. add() / merge() / to_json() / from_json()."""

    INTS = ("n", "texts", "chars", "wordsum", "questions", "laughs", "thanks", "sorry", "love", "amharic", "edits",
            "replies", "forwards", "bytes", "voice", "rounds", "video", "reacts")
    COUNTERS = tuple(_KEEP)

    def __init__(self):
        for k in self.INTS:
            setattr(self, k, 0)
        for k in self.COUNTERS:
            setattr(self, k, Counter())
        self.hours, self.week, self.months = [0] * 24, [0] * 7, [0] * 12
        self.days = Counter()  # date ordinal -> messages
        self.chats = Counter()  # chat id -> messages
        self.loved = None  # [reactions, text, chat id, iso date]
        self.longest = None  # [characters, text, chat id, iso date]
        self.first = None  # [iso date, text, chat id]: earliest message

    def add(self, m: Mine):
        d = m.date
        iso = d.isoformat()
        self.n += 1
        self.hours[d.hour] += 1
        self.week[d.weekday()] += 1
        self.months[d.month - 1] += 1
        self.days[d.toordinal()] += 1
        self.chats[m.chat] += 1
        kind = m.kind or ("link" if m.domains else "text")
        self.kinds[kind] += 1
        if m.fwd:
            self.forwards += 1
            self.fwd[m.fwd] += 1
        self.edits += bool(m.edited)
        self.replies += bool(m.reply)
        self.bytes += m.size or 0
        if kind == "voice":
            self.voice += m.secs
        elif kind == "round":
            self.rounds += m.secs
        elif kind == "video":
            self.video += m.secs
        if kind == "sticker" and m.sticker:
            self.stickers[emoji_key(m.sticker)] += 1
        for dmn in m.domains:
            self.domains[dmn] += 1
        for who in m.mentions:
            self.mentions[who] += 1
        if m.reactions:
            got = 0
            for emo, cnt in m.reactions:
                self.reactions[emoji_key(emo or "⭐")] += cnt
                got += cnt
            self.reacts += got
            if got and (self.loved is None or got > self.loved[0]):
                self.loved = [got, snippet(m.text) or f"({kind})", m.chat, iso]
        if self.first is None or iso < self.first[0]:
            self.first = [iso, snippet(m.text, 120) or f"({kind})", m.chat]
        text = m.text
        if not text or m.fwd:  # forwarded words aren't yours
            return
        self.texts += 1
        self.chars += len(text)
        self.questions += "?" in text
        self.laughs += bool(LAUGH_RE.search(text))
        self.thanks += bool(THANKS_RE.search(text))
        self.sorry += bool(SORRY_RE.search(text))
        self.love += bool(LOVE_RE.search(text))
        self.amharic += bool(AMHARIC_RE.search(text))
        if self.longest is None or len(text) > self.longest[0]:
            self.longest = [len(text), snippet(text, 160), m.chat, iso]
        for e in EMOJI_SEQ_RE.findall(text):
            self.emojis[emoji_key(e)] += 1
        for h in HASHTAG_RE.findall(text):
            self.hashtags["#" + h.lower()] += 1
        words = WORD_RE.findall(MENTION_RE.sub(" ", URL_RE.sub(" ", text)).lower())
        self.wordsum += len(words)
        for w in words:
            if w not in STOPWORDS and len(w) < 25:
                self.words[w] += 1
        if len(self.words) > WORDS_CAP:
            self.words = Counter(dict(self.words.most_common(WORDS_CAP // 3)))

    def merge(self, o: "Agg"):
        for k in self.INTS:
            setattr(self, k, getattr(self, k) + getattr(o, k))
        for k in self.COUNTERS:
            getattr(self, k).update(getattr(o, k))
        self.hours = [a + b for a, b in zip(self.hours, o.hours)]
        self.week = [a + b for a, b in zip(self.week, o.week)]
        self.months = [a + b for a, b in zip(self.months, o.months)]
        self.days.update(o.days)
        self.chats.update(o.chats)
        if o.loved and (not self.loved or o.loved[0] > self.loved[0]):
            self.loved = o.loved
        if o.longest and (not self.longest or o.longest[0] > self.longest[0]):
            self.longest = o.longest
        if o.first and (not self.first or o.first[0] < self.first[0]):
            self.first = o.first
        return self

    def to_json(self) -> dict:
        out = {k: getattr(self, k) for k in self.INTS}
        for k, keep in _KEEP.items():
            out[k] = getattr(self, k).most_common(keep)
        out.update(hours=self.hours, week=self.week, months=self.months, days=dict(self.days),
                   chats=dict(self.chats), loved=self.loved, longest=self.longest, first=self.first)
        return out

    @classmethod
    def from_json(cls, d: dict) -> "Agg":
        a = cls()
        for k in cls.INTS:
            setattr(a, k, int(d.get(k, 0)))
        for k in cls.COUNTERS:
            setattr(a, k, Counter({x: c for x, c in d.get(k, [])}))
        a.hours = list(d.get("hours", a.hours))
        a.week = list(d.get("week", a.week))
        a.months = list(d.get("months", a.months))
        a.days = Counter({int(x): c for x, c in d.get("days", {}).items()})
        a.chats = Counter({int(x): c for x, c in d.get("chats", {}).items()})
        a.loved, a.longest, a.first = d.get("loved"), d.get("longest"), d.get("first")
        return a


# ─────────────────────────────── one DM, both sides ───────────────────────────────


def gap_bucket(secs: float) -> int:
    return min(GAP_BUCKETS - 1, max(0, int(math.log(max(secs, GAP_MIN) / GAP_MIN, GAP_STEP))))


def hist_median(hist) -> float:
    """Median reply time from a bucket histogram (bucket middle), or None."""
    total = sum(hist)
    if total < 3:
        return None
    run = 0
    for i, c in enumerate(hist):
        run += c
        if run * 2 >= total:
            return GAP_MIN * GAP_STEP ** (i + 0.5)
    return None


class Duo:
    """You and one person in one period: who writes, who starts, how fast each answers."""

    def __init__(self):
        self.me = self.them = self.start_me = self.start_them = self.night = 0
        self.gap_me, self.gap_them = [0] * GAP_BUCKETS, [0] * GAP_BUCKETS
        self.days = set()

    @property
    def total(self):
        return self.me + self.them

    def merge(self, o: "Duo"):
        for k in ("me", "them", "start_me", "start_them", "night"):
            setattr(self, k, getattr(self, k) + getattr(o, k))
        self.gap_me = [a + b for a, b in zip(self.gap_me, o.gap_me)]
        self.gap_them = [a + b for a, b in zip(self.gap_them, o.gap_them)]
        self.days |= o.days
        return self

    def to_json(self):
        return {"me": self.me, "them": self.them, "sm": self.start_me, "st": self.start_them, "night": self.night,
                "gm": self.gap_me, "gt": self.gap_them, "days": sorted(self.days)}

    @classmethod
    def from_json(cls, d):
        x = cls()
        x.me, x.them, x.start_me, x.start_them, x.night = (int(d.get(k, 0)) for k in ("me", "them", "sm", "st", "night"))
        x.gap_me = list(d.get("gm", x.gap_me))
        x.gap_them = list(d.get("gt", x.gap_them))
        x.days = set(d.get("days", ()))
        return x

    def you_start(self):
        s = self.start_me + self.start_them
        return self.start_me / s if s >= 3 else None

    def reply_me(self):
        return hist_median(self.gap_me)

    def reply_them(self):
        return hist_median(self.gap_them)

    def streak(self):
        return longest_run(self.days)[0]


class DuoScan:
    """Feeds one DM's history (newest first) into per-year Duo objects."""

    def __init__(self, chat_id, years: dict):
        self.chat, self.years, self.prev = chat_id, years, None

    def _duo(self, y):
        res = self.years.get(y)
        if res is None:
            return None
        return res.duos.setdefault(self.chat, Duo())

    def feed(self, is_me: bool, when: datetime):
        duo = self._duo(when.year)
        if duo is not None:
            if is_me:
                duo.me += 1
            else:
                duo.them += 1
            duo.days.add(when.toordinal())
            duo.night += when.hour < 5
        if self.prev:
            n_me, n_when = self.prev
            gap = (n_when - when).total_seconds()
            newer = self._duo(n_when.year)
            if newer is not None:
                if gap > CONVO_GAP:
                    if n_me:
                        newer.start_me += 1
                    else:
                        newer.start_them += 1
                elif n_me != is_me and gap <= REPLY_WINDOW:
                    (newer.gap_me if n_me else newer.gap_them)[gap_bucket(gap)] += 1
        self.prev = (is_me, when)

    def finish(self):
        """The oldest message read starts a conversation too."""
        if self.prev:
            duo = self._duo(self.prev[1].year)
            if duo is not None:
                if self.prev[0]:
                    duo.start_me += 1
                else:
                    duo.start_them += 1
        self.prev = None


# ─────────────────────────────── one year ───────────────────────────────


class YearResult:
    """Everything read for one year (or, after merge_years, for several)."""

    def __init__(self, year=None):
        self.year = year
        self.agg = Agg()  # your messages to people and groups
        self.chats = {}  # chat id -> [title, kind, total messages or None, times you were tagged/replied]
        self.taggers = {}  # user id -> [name, times they tagged or replied to you]
        self.bots = Counter()  # bot id -> your messages
        self.saved = 0  # messages to Saved Messages
        self.channels = {}  # your channels: id -> {"posts", "views", "fwds", "reacts", "best": [views, text, iso]}
        self.joined = Counter()  # "groups" / "channels" you joined
        self.duos = {}  # chat id -> Duo (your top DMs)
        self.complete = False
        self.at = None  # when it was read (iso)

    def chat(self, cid, title, kind):
        row = self.chats.get(cid)
        if row is None:
            row = self.chats[cid] = [title, kind, None, 0]
        else:
            row[0], row[1] = title, kind
        return row

    def tagged_by(self, sid, name, n=1):
        row = self.taggers.setdefault(sid, [name, 0])
        row[0] = name or row[0]
        row[1] += n

    def channel(self, cid):
        return self.channels.setdefault(cid, {"posts": 0, "views": 0, "fwds": 0, "reacts": 0, "best": None})

    def merge(self, o: "YearResult"):
        self.agg.merge(o.agg)
        for cid, (title, kind, total, men) in o.chats.items():
            row = self.chats.get(cid)
            if row is None:
                self.chats[cid] = [title, kind, total, men]
            else:
                row[2] = (row[2] or 0) + total if total is not None else row[2]
                row[3] += men
        for sid, (name, n) in o.taggers.items():
            self.tagged_by(sid, name, n)
        self.bots.update(o.bots)
        self.saved += o.saved
        for cid, ch in o.channels.items():
            mine = self.channel(cid)
            for k in ("posts", "views", "fwds", "reacts"):
                mine[k] += ch[k]
            if ch["best"] and (not mine["best"] or ch["best"][0] > mine["best"][0]):
                mine["best"] = ch["best"]
        self.joined.update(o.joined)
        for cid, duo in o.duos.items():
            self.duos.setdefault(cid, Duo()).merge(duo)
        return self

    def to_json(self) -> dict:
        return {
            "v": VERSION, "year": self.year, "complete": self.complete, "at": self.at, "agg": self.agg.to_json(),
            "chats": self.chats, "taggers": self.taggers, "bots": dict(self.bots), "saved": self.saved,
            "channels": self.channels, "joined": dict(self.joined),
            "duos": {cid: d.to_json() for cid, d in self.duos.items()},
        }

    @classmethod
    def from_json(cls, d: dict):
        if not d or d.get("v") != VERSION:
            return None
        r = cls(d.get("year"))
        r.complete, r.at = bool(d.get("complete")), d.get("at")
        r.agg = Agg.from_json(d.get("agg", {}))
        r.chats = {int(k): list(v) for k, v in d.get("chats", {}).items()}
        r.taggers = {int(k): list(v) for k, v in d.get("taggers", {}).items()}
        r.bots = Counter({int(k): v for k, v in d.get("bots", {}).items()})
        r.saved = int(d.get("saved", 0))
        r.channels = {int(k): v for k, v in d.get("channels", {}).items()}
        r.joined = Counter(d.get("joined", {}))
        r.duos = {int(k): Duo.from_json(v) for k, v in d.get("duos", {}).items()}
        return r


def merge_years(results) -> YearResult:
    total = YearResult()
    for r in sorted(results, key=lambda r: r.year or 0):  # newer titles win
        total.merge(r)
    return total


# ─────────────────────────────── what the cards show ───────────────────────────────


def longest_run(ordinals) -> tuple:
    """(length, first day ordinal) of the longest run of consecutive days."""
    best, start, run, run_start, prev = 0, None, 0, None, None
    for o in sorted(ordinals):
        if prev is not None and o == prev + 1:
            run += 1
        else:
            run, run_start = 1, o
        if run > best:
            best, start = run, run_start
        prev = o
    return best, start


def nice_date(ordinal_or_iso, year=True) -> str:
    d = date.fromordinal(ordinal_or_iso) if isinstance(ordinal_or_iso, int) else datetime.fromisoformat(ordinal_or_iso)
    return f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if year else "")


def hour_label(h: int) -> str:
    return "12am" if h == 0 else "noon" if h == 12 else f"{h}am" if h < 12 else f"{h - 12}pm"


@dataclass
class Person:
    id: int
    name: str
    mine: int
    duo: Duo = None


@dataclass
class Group:
    id: int
    name: str
    mine: int
    total: int = None
    tagged: int = 0

    @property
    def share(self):
        return self.mine / self.total if self.total and self.total >= self.mine else None


class Recap:
    """Derived numbers for the cards, from one YearResult (a year or all of them merged)."""

    def __init__(self, res: YearResult, *, label: str, me_name: str, username: str = None, years: dict = None,
                 now: datetime = None, partial: str = None):
        self.res, self.a = res, res.agg
        self.label, self.me_name, self.username = label, me_name, username
        self.years = years or {}  # all-time: {year: messages}
        self.all_time = bool(years)
        self.now, self.partial = now, partial

    # ── volume and time ──
    @property
    def sent(self):
        return self.a.n

    def active_days(self):
        return len(self.a.days)

    def per_day(self):
        return self.sent / max(1, self.active_days())

    def streak(self):
        return longest_run(self.a.days)

    def busiest_day(self):
        return max(self.a.days.items(), key=lambda kv: (kv[1], -kv[0])) if self.a.days else None

    def busiest_hour(self):
        return max(range(24), key=lambda h: self.a.hours[h])

    def busiest_weekday(self):
        return max(range(7), key=lambda d: self.a.week[d])

    def busiest_month(self):
        return max(range(12), key=lambda m: self.a.months[m])

    def busiest_year(self):
        return max(self.years.items(), key=lambda kv: kv[1]) if self.years else None

    def night_share(self):
        return sum(self.a.hours[0:5]) / max(1, self.sent)

    def early_share(self):
        return sum(self.a.hours[5:8]) / max(1, self.sent)

    def since(self):
        """Earliest message date read (iso) or None."""
        return self.a.first[0] if self.a.first else None

    # ── who ──
    def _title(self, cid, fallback="Chat"):
        row = self.res.chats.get(cid)
        return row[0] if row and row[0] else fallback

    def _kind(self, cid):
        row = self.res.chats.get(cid)
        return row[1] if row else None

    def people(self, n=6) -> list:
        rows = [Person(cid, self._title(cid, "Someone"), c, self.res.duos.get(cid))
                for cid, c in self.a.chats.items() if self._kind(cid) == "dm"]
        rows.sort(key=lambda p: -p.mine)
        return rows[:n]

    def dm_messages(self):
        return sum(c for cid, c in self.a.chats.items() if self._kind(cid) == "dm")

    def group_messages(self):
        return sum(c for cid, c in self.a.chats.items() if self._kind(cid) == "group")

    def groups(self, n=5) -> list:
        rows = [Group(cid, self._title(cid), c, self.res.chats[cid][2], self.res.chats[cid][3])
                for cid, c in self.a.chats.items() if self._kind(cid) == "group"]
        rows.sort(key=lambda g: -g.mine)
        return rows[:n]

    def counts(self):
        """(people, groups) you wrote to."""
        kinds = Counter(self._kind(cid) for cid in self.a.chats)
        return kinds["dm"], kinds["group"]

    def tagged_total(self):
        return sum(row[3] for row in self.res.chats.values())

    def taggers(self, n=3):
        rows = sorted(self.res.taggers.items(), key=lambda kv: -kv[1][1])
        return [(sid, name, cnt) for sid, (name, cnt) in rows[:n] if cnt]

    def shoutouts(self, n=3):
        return self.a.mentions.most_common(n)

    def bots(self, n=3):
        return [(bid, self._title(bid, "a bot"), c) for bid, c in self.res.bots.most_common(n)]

    def top_forward_source(self):
        top = self.a.fwd.most_common(1)
        return top[0] if top else None

    # ── content ──
    def media_mix(self) -> list:
        """[(label, count, share)] biggest first, zeros dropped."""
        total = max(1, self.sent)
        rows = []
        for kinds, label in MEDIA_GROUPS:
            c = sum(self.a.kinds.get(k, 0) for k in kinds)
            if label == "Polls, places & more":
                known = {k for ks, _ in MEDIA_GROUPS for k in ks}
                c += sum(v for k, v in self.a.kinds.items() if k not in known)
            if c:
                rows.append((label, c, c / total))
        rows.sort(key=lambda r: -r[1])
        return rows

    def top_words(self, n=10):
        return [w for w, _ in self.a.words.most_common(n)]

    def amharic_share(self):
        return self.a.amharic / self.a.texts if self.a.texts else 0

    def avg_chars(self):
        return self.a.chars / self.a.texts if self.a.texts else 0

    def avg_words(self):
        return self.a.wordsum / self.a.texts if self.a.texts else 0

    def kind_share(self, *kinds):
        return sum(self.a.kinds.get(k, 0) for k in kinds) / max(1, self.sent)

    def my_reply_median(self):
        hist = [0] * GAP_BUCKETS
        for duo in self.res.duos.values():
            hist = [a + b for a, b in zip(hist, duo.gap_me)]
        return hist_median(hist)

    # ── personality ──
    def persona(self) -> tuple:
        """(title, why) for the cover."""
        texts = max(1, self.a.texts)
        people = self.people(1)
        dm = max(1, self.dm_messages())
        top_share = people[0].mine / dm if people and self.dm_messages() >= 200 else 0
        reply = self.my_reply_median()
        pct = lambda x: f"{x * 100:.0f}%"
        cands = [
            (self.night_share() / 0.16, "The Midnight Philosopher", f"{pct(self.night_share())} of your messages after midnight"),
            (self.early_share() / 0.12, "The Sunrise Texter", f"{pct(self.early_share())} of your messages before 8am"),
            (self.kind_share("voice") / 0.08, "The Voice Note Virtuoso", f"{fmt_dur(self.a.voice)} of voice notes"),
            (self.kind_share("sticker") / 0.14, "The Sticker Sorcerer", f"{self.a.kinds['sticker']:,} stickers sent"),
            (self.kind_share("gif") / 0.06, "The GIF Lord", f"{self.a.kinds['gif']:,} GIFs sent"),
            (self.a.forwards / max(1, self.sent) / 0.18, "The Meme Courier", f"{self.a.forwards:,} messages forwarded"),
            (self.group_messages() / max(1, self.sent) / 0.62, "The Group Chat Legend",
             f"{pct(self.group_messages() / max(1, self.sent))} of your messages in groups"),
            (top_share / 0.42, "The Ride-or-Die Bestie", f"{pct(top_share)} of your DMs went to {people[0].name}" if people else ""),
            (self.kind_share("link") / 0.07, "The Link Librarian", f"{self.a.kinds['link']:,} links shared"),
            (self.avg_words() / 13, "The Novelist", f"{self.avg_words():.0f} words per message"),
            (self.a.questions / texts / 0.2, "The Curious Mind", f"{pct(self.a.questions / texts)} of your messages ask something"),
            (self.a.laughs / texts / 0.1, "The Resident Comedian", f"you laughed {self.a.laughs:,} times"),
            (self.a.thanks / texts / 0.035, "The Gratitude Machine", f"you said thanks {self.a.thanks:,} times"),
            (self.kind_share("photo") / 0.14, "The Photographer", f"{self.a.kinds['photo']:,} photos sent"),
            ((45 / reply) if reply else 0, "The Speed Texter", f"you answer in {fmt_secs(reply)}" if reply else ""),
        ]
        score, title, why = max(cands, key=lambda c: c[0])
        if score >= 1:
            return title, why
        if self.sent >= 50_000:
            return "The Telegram Machine", f"{self.sent:,} messages"
        return "The Steady Chatter", f"{self.per_day():.0f} messages a day, every day"

    def facts(self) -> list:
        """[(value, label, emoji or None)] for the 'by the numbers' grid, most interesting first."""
        a, out = self.a, []

        def add(cond, value, label, icon=None):
            if cond:
                out.append((value, label, icon))

        add(self.res.saved, f"{self.res.saved:,}", "notes to yourself in Saved Messages", "📌")
        bots = self.bots(1)
        add(bots, f"{sum(self.res.bots.values()):,}", f"messages to bots, most to {bots[0][1]}" if bots else "", "🤖")
        src = self.top_forward_source()
        add(a.forwards, f"{a.forwards:,}", f"forwards, most from {src[0]}" if src else "forwards", "↪")
        add(a.voice >= 60, fmt_dur(a.voice), "of voice notes recorded", "🎙")
        add(a.thanks, f"{a.thanks:,}", "times you said thank you", "🙏")
        add(a.laughs, f"{a.laughs:,}", "times you laughed (haha, lol, ሃሃ)", "😂")
        add(a.edits, f"{a.edits:,}", "messages you edited after sending", "✏")
        add(a.bytes >= 50 << 20, human_bytes(a.bytes), "of photos, videos and files shared", "📦")
        top_sticker = a.stickers.most_common(1)
        add(a.kinds.get("sticker"), f"{a.kinds.get('sticker', 0):,}", "stickers sent, this one the most",
            top_sticker[0][0] if top_sticker else "🎨")
        joined = self.res.joined
        add(joined.get("groups") or joined.get("channels"), f"{joined.get('groups', 0) + joined.get('channels', 0):,}",
            f"groups and channels joined ({joined.get('groups', 0)} groups)", "🚪")
        add(a.sorry, f"{a.sorry:,}", "times you said sorry", "🙈")
        add(a.questions, f"{a.questions:,}", "questions you asked", "❓")
        add(a.love, f"{a.love:,}", "messages with love in them", "❤")
        add(a.longest, f"{a.longest[0]:,}" if a.longest else "", "characters in your longest message", "📜")
        add(a.kinds.get("poll"), f"{a.kinds.get('poll', 0):,}", "polls you started", "📊")
        return out


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
