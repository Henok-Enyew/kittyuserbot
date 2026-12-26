# Date and time understanding for the knowledge base (.remember), without AI.
#
# The AI is good at spotting *which words* carry a date ("by Friday", "Tahsas 12",
# "on november 30") but bad at calendar arithmetic (it once turned "by Friday" on a
# Saturday into the wrong Friday). So the AI only hands over the phrase, and this
# module does the arithmetic. When no AI is available it scans the raw text itself.
#
#   find_when("send it by friday 5pm", base)      -> When(Fri 17:00, has_time=True)
#   find_when("ልደቷ ታህሳስ 12 ነው", base)            -> When(Dec 21, yearly=("ethiopian", 4, 12))
#   next_yearly("gregorian", 2, 29, date(2027,1,1)) -> 2027-02-28
#
# Understands (English and Amharic): today / tonight / tomorrow / day after tomorrow,
# weekdays ("by friday", "next monday", "ዓርብ"), "in 3 days" / "2 hours from now",
# next week / this weekend / end of the week / end of the month / next month,
# dates ("nov 30", "30th of november", "2026-12-04", "4/12"), Ethiopian months
# ("tahsas 12", "ታህሳስ 12", "በህዳር 25"), and times ("5pm", "17:30", "at 9", "noon",
# "morning", "ማታ"). Relative words are resolved from `base`: the moment the message
# was written, not the moment it was saved.

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .digest_builder import ADDIS_TZ
from .ethiocal import MONTHS_EN, WEEKDAYS_EN, is_eth_leap, to_ethiopian, to_gregorian


@dataclass
class When:
    at: datetime  # Addis Ababa time; midnight when has_time is False
    has_time: bool
    phrase: str  # the words that gave the date
    yearly: tuple = None  # ("gregorian"|"ethiopian", month, day) when a month+day had no year
    calendar: str = "gregorian"

    @property
    def day(self) -> date:
        return self.at.date()


# ───────────────────────────── vocabulary ─────────────────────────────

_GREG_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_ETH_MONTHS = {}
for _num, _names in {
    1: "meskerem meskerem meskeram መስከረም",
    2: "tikimt tikemt tekemt tiqimt tikimit ጥቅምት",
    3: "hidar hedar ኅዳር ህዳር ሕዳር",
    4: "tahsas tahesas tahisas tahsass ታኅሣሥ ታህሳስ ታሕሳስ ታኅሳስ ታህሣሥ",
    5: "tir ter ጥር",
    6: "yekatit yakatit የካቲት",
    7: "megabit magabit መጋቢት",
    8: "miyazya miyazia miazia miyaziya ሚያዝያ ሚያዚያ",
    9: "ginbot genbot ግንቦት",
    10: "sene senie ሰኔ",
    11: "hamle hamlie ሐምሌ ሀምሌ",
    12: "nehase nehasse nehasie ነሐሴ ነሀሴ ነኀሴ",
    13: "pagume pagumen ጳጉሜ ጳጉሜን ጷጉሜ",
}.items():
    for _n in _names.split():
        _ETH_MONTHS[_n] = _num

_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
    "ሰኞ": 0, "ማክሰኞ": 1, "ረቡዕ": 2, "ረቡእ": 2, "ሐሙስ": 3, "ሀሙስ": 3, "ዓርብ": 4, "አርብ": 4,
    "ቅዳሜ": 5, "እሑድ": 6, "እሁድ": 6,
}
# Short forms are real English words too ("sat", "wed", "sun"), so they only count
# after a word like "on" / "by" / "next".
_WEEKDAY_ABBR = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3, "fri": 4, "sat": 5, "sun": 6}
_WEEKDAY_LEAD = r"(?:on|by|this|next|coming|until|till|before|due)"

# Amharic prepositions are written joined to the word: በዓርብ (on Friday), እስከ ዓርብ (until Friday).
_AM_PREFIXES = ("እስከ", "በ", "ለ", "ከ")

_UNITS = {
    "minute": ("minutes", 1), "minutes": ("minutes", 1), "min": ("minutes", 1), "mins": ("minutes", 1),
    "hour": ("hours", 1), "hours": ("hours", 1), "hr": ("hours", 1), "hrs": ("hours", 1),
    "day": ("days", 1), "days": ("days", 1), "week": ("days", 7), "weeks": ("days", 7),
    "month": ("months", 1), "months": ("months", 1),
}

_TIME_WORDS = {
    "noon": (12, 0), "midday": (12, 0), "midnight": (23, 59), "morning": (9, 0), "afternoon": (14, 0),
    "evening": (18, 0), "tonight": (20, 0), "night": (20, 0), "eod": (17, 0), "end of day": (17, 0),
    "end of the day": (17, 0), "ጠዋት": (9, 0), "ከሰዓት": (14, 0), "ከሰአት": (14, 0), "ማታ": (19, 0),
    "ምሽት": (19, 0),
}


def _strip_am_prefix(token: str) -> str:
    for p in _AM_PREFIXES:
        if token.startswith(p) and len(token) > len(p) + 1:
            rest = token[len(p) :]
            if rest in _ETH_MONTHS or rest in _WEEKDAYS:
                return rest
    return token


def _normalize(text: str) -> str:
    s = (text or "").lower().replace("’", "'").replace("\u200b", " ")
    s = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"[!?;\"()\[\]{}<>|*_~#]", " ", s)
    tokens = [_strip_am_prefix(t) for t in s.split()]
    return " " + " ".join(tokens) + " "


# ───────────────────────────── times ─────────────────────────────

_T_AMPM = re.compile(r"(?<![\d:/.])(?:at\s*)?(\d{1,2})(?:[:.](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])")
_T_24 = re.compile(r"(?<![\d:/.])(?:at\s*)?([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
_T_AT = re.compile(
    r"(?:\b(?:at|around|about)\s+|@\s*)(\d{1,2})(?![\d:/.])\b"
    r"(?!\s*(?:days?|weeks?|months?|years?|hours?|hrs?|minutes?|mins?|%))"
)
# "10 in the morning", "7 in the evening", "9 tonight", "10 o'clock"
_HALF_OF_DAY = {"morning": "am", "afternoon": "pm", "evening": "pm", "night": "pm", "tonight": "pm",
                "ጠዋት": "am", "ከሰዓት": "pm", "ከሰአት": "pm", "ማታ": "pm", "ምሽት": "pm"}
_T_PART = re.compile(
    r"(?<![\d:/.])(\d{1,2})(?:[:.](\d{2}))?\s*(?:o'?clock\s*)?(?:(?:in the|at|this)\s+)?"
    r"(morning|afternoon|evening|tonight|night)(?![a-z])"
)
_T_OCLOCK = re.compile(r"(?<![\d:/.])(\d{1,2})\s*o'?clock")


def _half_of_day(s: str):
    """'am' / 'pm' when the text names a part of the day, else None."""
    for word, half in _HALF_OF_DAY.items():
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", s):
            return half
    return None


def _clock(hour: int, half):
    """12-hour clock + am/pm (or a guess: 1-7 means PM, as in "at 3") -> 24-hour hour."""
    if half == "am":
        return hour % 12
    if half == "pm":
        return hour % 12 + 12
    return (hour + 12 if hour <= 7 else hour) % 24


def find_time(s: str):
    """(hour, minute, matched text) from normalized text, or None."""
    m = _T_AMPM.search(s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if 1 <= hour <= 12 and minute < 60:
            pm = m.group(3).startswith("p")
            hour = (hour % 12) + (12 if pm else 0)
            return hour, minute, m.group(0).strip()
    m = _T_24.search(s)
    if m:
        return int(m.group(1)), int(m.group(2)), m.group(0).strip()
    m = _T_PART.search(s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if 1 <= hour <= 12 and minute < 60:
            return _clock(hour, _HALF_OF_DAY[m.group(3)]), minute, m.group(0).strip()
    m = _T_AT.search(s) or _T_OCLOCK.search(s)
    if m:
        hour = int(m.group(1))
        if 1 <= hour <= 12:
            # "tomorrow morning at 10" -> 10 AM, "tonight at 9" -> 9 PM, plain "at 3" -> 3 PM
            return _clock(hour, _half_of_day(s)), 0, m.group(0).strip()
    for word in sorted(_TIME_WORDS, key=len, reverse=True):
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", s):
            hour, minute = _TIME_WORDS[word]
            return hour, minute, word
    return None


# ───────────────────────────── dates ─────────────────────────────


def _local_midnight(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=ADDIS_TZ)


def _safe_greg(year: int, month: int, day: int):
    try:
        return date(year, month, day)
    except ValueError:
        if month == 2 and day == 29:
            return date(year, 2, 28)
        return None


def next_yearly(calendar: str, month: int, day: int, after: date) -> date:
    """Next date on or after `after` with this month/day in the given calendar."""
    if calendar == "ethiopian":
        eth_year = to_ethiopian(after)[0]
        for y in (eth_year - 1, eth_year, eth_year + 1, eth_year + 2):
            d = day
            if month == 13:
                d = min(day, 6 if is_eth_leap(y) else 5)
            try:
                g = to_gregorian(y, month, d)
            except ValueError:
                continue
            if g >= after:
                return g
        raise ValueError("no Ethiopian occurrence found")
    for y in (after.year, after.year + 1, after.year + 2):
        g = _safe_greg(y, month, day)
        if g and g >= after:
            return g
    raise ValueError("no occurrence found")


def _month_day_candidates(s: str, today: date):
    """Explicit calendar dates: ISO, d/m(/y), 'nov 30', '30 of november', Ethiopian months."""
    out = []
    for m in re.finditer(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)", s):
        d = _safe_greg(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            out.append((m.start(), d, None, "gregorian", m.group(0)))
    for m in re.finditer(r"(?<![\d:/.])(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?![\d/:])", s):
        if not m.group(3) and not _date_cue_before(s, m):
            continue  # "24/7", "1/2 kg" are not dates; "on 4/12" / "by 4/12" are
        a, b = int(m.group(1)), int(m.group(2))
        # day/month (how dates are written in Ethiopia), unless only month/day makes sense
        day, month = (b, a) if b > 12 >= a else (a, b)
        year = m.group(3)
        out.extend(_with_year(m, month, day, year, today))
    names = "|".join(sorted(_GREG_MONTHS, key=len, reverse=True))
    for m in re.finditer(rf"(?<!\w)({names})\.?\s+(\d{{1,2}})(?!\d)(?:\s*,?\s*(\d{{4}}))?", s):
        out.extend(_with_year(m, _GREG_MONTHS[m.group(1)], int(m.group(2)), m.group(3), today))
    for m in re.finditer(rf"(?<![\d:])(\d{{1,2}})\s+(?:of\s+)?({names})(?!\w)(?:\s*,?\s*(\d{{4}}))?", s):
        out.extend(_with_year(m, _GREG_MONTHS[m.group(2)], int(m.group(1)), m.group(3), today))
    eth = "|".join(sorted((re.escape(k) for k in _ETH_MONTHS), key=len, reverse=True))
    for pat, mi, di in (
        (rf"(?<!\w)({eth})\s*(\d{{1,2}})(?!\d)(?:\s*,?\s*(\d{{4}}))?", 1, 2),
        (rf"(?<![\d:])(\d{{1,2}})\s*(?:of\s+)?({eth})(?!\w)(?:\s*,?\s*(\d{{4}}))?", 2, 1),
    ):
        for m in re.finditer(pat, s):
            month, day = _ETH_MONTHS[m.group(mi)], int(m.group(di))
            if not 1 <= day <= 30:
                continue
            year = m.group(3)
            try:
                if year:
                    g = to_gregorian(int(year), month, day)
                    out.append((m.start(), g, None, "ethiopian", m.group(0).strip()))
                else:
                    g = next_yearly("ethiopian", month, day, today)
                    out.append((m.start(), g, ("ethiopian", month, day), "ethiopian", m.group(0).strip()))
            except ValueError:
                continue
    return out


_DATE_CUE = re.compile(r"(?:\b(?:on|by|due|before|until|till|date|deadline|from|for)|በ|እስከ)\s*$")


def _date_cue_before(s: str, m) -> bool:
    """A bare d/m counts as a date after 'on', 'by', 'due'... or when it is the whole phrase."""
    return bool(_DATE_CUE.search(s[max(0, m.start() - 14) : m.start()])) or s.strip() == m.group(0)


def _with_year(m, month, day, year, today):
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return []
    if year:
        y = int(year)
        y = y + 2000 if y < 100 else y
        d = _safe_greg(y, month, day)
        return [(m.start(), d, None, "gregorian", m.group(0).strip())] if d else []
    try:
        d = next_yearly("gregorian", month, day, today)
    except ValueError:
        return []
    return [(m.start(), d, ("gregorian", month, day), "gregorian", m.group(0).strip())]


def _weekday_candidates(s: str, today: date):
    out = []
    full = "|".join(sorted((re.escape(k) for k in _WEEKDAYS), key=len, reverse=True))
    abbr = "|".join(sorted(_WEEKDAY_ABBR, key=len, reverse=True))
    pats = (
        (rf"(?<!\w)(?:(next|this|coming)\s+)?({full})(?!\w)", _WEEKDAYS),
        (rf"(?<!\w){_WEEKDAY_LEAD}\s+(?:(next|this|coming)\s+)?({abbr})\.?(?!\w)", _WEEKDAY_ABBR),
    )
    for pat, table in pats:
        for m in re.finditer(pat, s):
            wd = table[m.group(2)]
            ahead = (wd - today.weekday()) % 7
            if m.group(1) == "next" or re.search(r"\bnext\s+$", s[: m.start()]):
                # "next friday" = the friday of next week
                start_next_week = today + timedelta(days=7 - today.weekday())
                d = start_next_week + timedelta(days=wd)
            else:
                d = today + timedelta(days=ahead)
            out.append((m.start(), d, None, "gregorian", m.group(0).strip()))
    return out


def _relative_candidates(s: str, base: datetime):
    """Day words and periods. Items: (pos, date, datetime-or-None, phrase)."""
    today = base.date()
    out = []
    table = [
        (r"day after tomorrow|overmorrow|ከነገ ወዲያ", 2),
        (r"tomorrow|tmrw|tmr|ነገ", 1),
        (r"today|tonight|this evening|ዛሬ", 0),
    ]
    for pat, days in table:
        for m in re.finditer(rf"(?<!\w)(?:{pat})(?!\w)", s):
            out.append((m.start(), today + timedelta(days=days), None, m.group(0)))
    for m in re.finditer(r"(?<!\w)(?:in|after|within)\s+(?:about\s+|around\s+|like\s+|just\s+)?(\d{1,3}|a|an|one|two|three)\s+([a-z]+)(?:\s+from now)?|(?<!\w)(\d{1,3})\s+([a-z]+)\s+from now", s):
        num = m.group(1) or m.group(3)
        unit = m.group(2) or m.group(4)
        if unit not in _UNITS:
            continue
        n = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}.get(num) or int(num)
        kind, mult = _UNITS[unit]
        if kind == "minutes":
            out.append((m.start(), None, base + timedelta(minutes=n), m.group(0)))
        elif kind == "hours":
            out.append((m.start(), None, base + timedelta(hours=n), m.group(0)))
        elif kind == "days":
            out.append((m.start(), today + timedelta(days=n * mult), None, m.group(0)))
        else:
            month = today.month - 1 + n
            y, mo = today.year + month // 12, month % 12 + 1
            out.append((m.start(), _safe_greg(y, mo, min(today.day, 28)) or today, None, m.group(0)))
    periods = [
        (r"next week", lambda: today + timedelta(days=7 - today.weekday())),
        (r"(?:end of (?:the |this )?week|eow)", lambda: today + timedelta(days=(4 - today.weekday()) % 7)),
        (r"(?:this )?weekend", lambda: today + timedelta(days=(5 - today.weekday()) % 7)),
        (r"(?:end of (?:the |this )?month|eom)", lambda: (today.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)),
        (r"next month", lambda: (today.replace(day=28) + timedelta(days=4)).replace(day=1)),
    ]
    for pat, fn in periods:
        for m in re.finditer(rf"(?<!\w){pat}(?!\w)", s):
            out.append((m.start(), fn(), None, m.group(0)))
    return out


def find_when(text: str, base: datetime = None):
    """Best date/time mentioned in `text`, resolved against `base` (Addis time). None if none."""
    base = (base or datetime.now(ADDIS_TZ)).astimezone(ADDIS_TZ)
    today = base.date()
    s = _normalize(text)

    explicit = _month_day_candidates(s, today)
    weekday = _weekday_candidates(s, today)
    relative = _relative_candidates(s, base)
    clock = find_time(s)

    # An exact date beats a weekday, which beats "tomorrow" / "next week" / "in 3 days".
    for group in (explicit, weekday):
        if group:
            _pos, d, yearly, calendar, phrase = min(group, key=lambda c: c[0])
            return _finish(d, clock, phrase, yearly, calendar, base)
    if relative:
        _pos, d, exact, phrase = min(relative, key=lambda c: c[0])
        if exact is not None:
            return When(at=exact.replace(second=0, microsecond=0), has_time=True, phrase=phrase)
        if clock is None and re.search(r"(?<!\w)(?:tonight|this evening)(?!\w)", phrase):
            clock = (20, 0, phrase)
        return _finish(d, clock, phrase, None, "gregorian", base)
    if clock:
        hour, minute, phrase = clock
        if phrase in _TIME_WORDS and phrase not in ("noon", "midday", "midnight", "tonight", "eod", "end of day", "end of the day"):
            return None  # a bare "morning" / "night" is not a date
        at = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= base:
            at += timedelta(days=1)
        return When(at=at, has_time=True, phrase=phrase)
    return None


def _finish(d, clock, phrase, yearly, calendar, base):
    if clock:
        hour, minute, tphrase = clock
        at = datetime.combine(d, time(hour, minute), tzinfo=ADDIS_TZ)
        return When(at=at, has_time=True, phrase=f"{phrase} {tphrase}".strip(), yearly=yearly, calendar=calendar)
    return When(at=_local_midnight(d), has_time=False, phrase=phrase, yearly=yearly, calendar=calendar)


def parse_iso_date(value: str, time_value: str = None):
    """A model's 'YYYY-MM-DD' (+ optional 'HH:MM') as (Addis datetime, has_time), or None."""
    try:
        d = date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        return None
    if time_value:
        m = re.match(r"^\s*([01]?\d|2[0-3]):([0-5]\d)", str(time_value))
        if m:
            return datetime.combine(d, time(int(m.group(1)), int(m.group(2))), tzinfo=ADDIS_TZ), True
    return _local_midnight(d), False


# ───────────────────────────── prompt helpers ─────────────────────────────


def eth_label(d: date) -> str:
    y, m, day = to_ethiopian(d)
    return f"{MONTHS_EN[m - 1]} {day}, {y}"


def calendar_hint(base: datetime, days: int = 14) -> str:
    """Today plus the next `days` dates with weekdays, so a model never has to count."""
    base = base.astimezone(ADDIS_TZ)
    today = base.date()
    lines = [
        f"{WEEKDAYS_EN[today.weekday()]} {today.isoformat()} {base:%H:%M} (Africa/Addis_Ababa); "
        f"Ethiopian calendar: {eth_label(today)}"
    ]
    nxt = [f"{WEEKDAYS_EN[(today + timedelta(days=i)).weekday()][:3]} {(today + timedelta(days=i)).isoformat()}" for i in range(1, days + 1)]
    lines.append("Next days: " + ", ".join(nxt))
    return "\n".join(lines)


def fmt_day(d: date, today: date = None) -> str:
    """'today', 'tomorrow', 'Fri Dec 4' or 'Fri Dec 4 2027' for display."""
    today = today or datetime.now(ADDIS_TZ).date()
    if d == today:
        return "today"
    if d == today + timedelta(days=1):
        return "tomorrow"
    label = f"{WEEKDAYS_EN[d.weekday()][:3]} {d:%b} {d.day}"
    return label if d.year == today.year else f"{label} {d.year}"


def fmt_when(at: datetime, has_time: bool, today: date = None) -> str:
    at = at.astimezone(ADDIS_TZ)
    label = fmt_day(at.date(), today)
    if has_time:
        label += f", {at:%I:%M %p}".replace(" 0", " ")
    return label
