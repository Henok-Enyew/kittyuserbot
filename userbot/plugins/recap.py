# Telegram Recap: your whole account, Spotify-Wrapped style. No AI, no Premium.
#
#   .recap              this year so far
#   .recap 2024         one year          · .recap last year
#   .recap all          every year since your first message
#   .recap ... -here    post the cards in this chat (default: Saved Messages, since they show who you talk to)
#   .recap ... -fresh   read again instead of using what was saved
#   .recap stop         stop reading; the cards come from what was read so far
#
# How it stays fast:
#   * only YOUR messages are read (a search filtered to you), not everyone's;
#   * chats with nothing in the period are skipped from the dialog list alone;
#   * a group's size in a year comes from two message ids, not from reading it;
#   * both sides are read only for your top DMs (reply speed, who starts);
#   * finished years are saved (kitty_kv RECAP_Y<year>), so "all" reads a past year once,
#     ever; this year is saved for 6 hours.
# Everything is kept as counters (recap_stats), so memory stays flat at any size.

import asyncio
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from io import BytesIO

import requests
from PIL import Image
from telethon import errors, types

from userbot import catub

from ..Config import Config
from ..core.logger import logging
from ..core.managers import edit_delete, edit_or_reply
from ..helpers.functions.kittychat import esc, media_kind, name_of
from ..helpers.functions.kittytime import now_local, to_local
from ..helpers.functions.recap_cards import Assets, needed_emojis, render_all
from ..helpers.functions.recap_stats import (
    WEEKDAYS,
    DuoScan,
    Mine,
    Recap,
    YearResult,
    domain_of,
    hour_label,
    merge_years,
    nice_date,
    snippet,
)
from ..helpers.functions.wrapped_card import compact, fmt_dur
from ..sql_helper.kitty_kv_sql import kv_get_json, kv_set_json

plugin_category = "fun"
LOGS = logging.getLogger(__name__)

FIRST_YEAR = 2013  # Telegram's launch
CACHE_HOURS = 6  # this year's saved recap is reused for this long
TOP_DUOS = 6  # DMs read from both sides
DUO_CAP = 40_000  # most messages read from one of those DMs
CHANNEL_CAP = 20_000  # most posts read from one of your channels
MENTION_CAP = 5_000  # most mentions read from one group
WAIT = 0.25  # seconds between Telegram requests while reading
PROGRESS_EVERY = 4.0
SERVICE_IDS = (777000, 42777)
EMOJI_DIR = os.path.join(Config.TMP_DOWNLOAD_DIRECTORY, "recap-emoji")
EMOJI_URLS = (
    "https://cdn.jsdelivr.net/gh/googlefonts/noto-emoji@v2.047/png/128/emoji_u{noto}.png",
    "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/{tw}.png",
)
_RUN = {"busy": False, "stop": False}


@catub.cat_cmd(
    pattern=r"recap(?:\s+([\s\S]+))?$",
    command=("recap", plugin_category),
    info={
        "header": "Your Telegram Recap: story cards about your whole account (people, groups, bots, habits).",
        "description": (
            "Reads the messages you sent everywhere (DMs, groups, bots, Saved Messages, your channels) and "
            "draws up to 12 story cards: messages and active days, the hour and weekday you text most, your "
            "longest streak and busiest day, your people (reply speed, who starts, streaks), group life (your "
            "share, who tags you), top words and emojis, Amharic share, what your messages were made of, "
            "reactions you got and your most loved message, shout-outs, your channels' views, and a page of "
            "little numbers (thanks, laughs, edits, voice time, files). Finished years are saved, so `all` "
            "reads each past year only once. The cards go to Saved Messages unless you add -here."
        ),
        "options": {
            "(nothing)": "this year so far",
            "<year>": "one year: 2024",
            "last year": "last year",
            "all": "every year since your first message",
            "-here": "post the cards in this chat",
            "-fresh": "read again instead of using the saved recap",
            "stop": "stop a recap that is still reading",
        },
        "usage": ["{tr}recap", "{tr}recap <year|all> [-here] [-fresh]", "{tr}recap stop"],
        "examples": ["{tr}recap", "{tr}recap 2025", "{tr}recap all", "{tr}recap -here"],
    },
)
async def recap_cmd(event):
    "Your Telegram Recap."
    arg = (event.pattern_match.group(1) or "").strip()
    if arg.lower() == "stop":
        if not _RUN["busy"]:
            return await edit_delete(event, "`No recap is running.`", 5)
        _RUN["stop"] = True
        return await edit_delete(event, "`Stopping… the cards come from what was read so far.`", 6)
    if _RUN["busy"]:
        return await edit_delete(event, "`A recap is already running. .recap stop ends it.`", 8)
    opts = parse_args(arg, now_local())
    if opts.get("error"):
        return await edit_delete(event, f"`{opts['error']}`\nSee `.help recap`.", 10)
    _RUN.update(busy=True, stop=False)
    try:
        await _recap(event, opts)
    except Exception as e:  # never leave the status message hanging
        LOGS.exception("recap failed")
        await edit_or_reply(event, f"`Recap failed: {e.__class__.__name__}: {e}`")
    finally:
        _RUN.update(busy=False, stop=False)


def parse_args(arg: str, now) -> dict:
    opts = {"year": None, "all": False, "here": False, "fresh": False}
    words = arg.lower().replace(",", " ").split()
    for w in words:
        t = w.lstrip("-")
        if t in ("here", "h"):
            opts["here"] = True
        elif t in ("fresh", "refresh", "new", "f"):
            opts["fresh"] = True
        elif t in ("all", "ever", "alltime", "all-time", "full", "everything", "lifetime", "a"):
            opts["all"] = True
        elif t.isdigit() and len(t) == 4:
            opts["year"] = int(t)
        elif t == "last":
            opts["year"] = now.year - 1
        elif t in ("year", "this", "thisyear"):
            pass
        else:
            return {"error": f"Unknown option: {w}"}
    if opts["year"] is not None and not FIRST_YEAR <= opts["year"] <= now.year:
        return {"error": f"Pick a year from {FIRST_YEAR} to {now.year}."}
    if opts["year"] is not None and opts["all"]:
        return {"error": "Pick one year or all, not both."}
    return opts


# ───────────────────────────── cache ─────────────────────────────


def _key(year):
    return f"RECAP_Y{year}"


def _cached(year, now, fresh):
    if fresh:
        return None
    res = YearResult.from_json(kv_get_json(_key(year)))
    if res is None or not res.complete:
        return None
    if year >= now.year:
        try:
            at = datetime.fromisoformat(res.at)
        except (TypeError, ValueError):
            return None
        if (now - at).total_seconds() > CACHE_HOURS * 3600:
            return None
    return res


def _save(results, now):
    for y, res in results.items():
        if res.complete and y <= now.year:
            try:
                kv_set_json(_key(y), res.to_json())
            except Exception as e:  # the recap still gets sent
                LOGS.warning(f"recap: could not save {y}: {e}")


def _blocks(years):
    """[2019, 2020, 2023] -> [(2019, 2020), (2023, 2023)]"""
    out = []
    for y in sorted(years):
        if out and y == out[-1][1] + 1:
            out[-1] = (out[-1][0], y)
        else:
            out.append((y, y))
    return out


# ───────────────────────────── reading ─────────────────────────────


class _Progress:
    def __init__(self, status):
        self.status, self.t0, self.last = status, time.monotonic(), 0.0

    async def show(self, text, read, frac=None, force=False):
        now = time.monotonic()
        if not force and now - self.last < PROGRESS_EVERY:
            return
        self.last = now
        rate = read / max(now - self.t0, 0.001)
        line = f"{text}\n{compact(read)} of your messages read · {rate:,.0f}/s"
        if frac and 0.03 < frac < 1:
            line += f" · {frac * 100:.0f}% · ~{fmt_dur((now - self.t0) * (1 - frac) / frac)} left"
        line += "\n.recap stop to finish early"
        try:
            await self.status.edit(f"`{line}`")
        except errors.FloodWaitError:
            self.last = now + 30
        except Exception:
            pass


def _kind(ent):
    if isinstance(ent, types.User):
        if ent.is_self:
            return "saved"
        if ent.id in SERVICE_IDS:
            return None
        return "bot" if ent.bot else "dm"
    if isinstance(ent, types.Chat):
        return None if getattr(ent, "deactivated", False) or getattr(ent, "left", False) else "group"
    if isinstance(ent, types.Channel):
        if ent.megagroup or getattr(ent, "gigagroup", False):
            return "group"
        rights = getattr(ent, "admin_rights", None)
        if ent.creator or (rights and rights.post_messages):
            return "mychannel"
        return "channel"
    return None


def _reactions(m) -> tuple:
    res = getattr(getattr(m, "reactions", None), "results", None)
    if not res:
        return ()
    out = []
    for r in res:
        rx = r.reaction
        emo = getattr(rx, "emoticon", None) or ("⭐" if isinstance(rx, getattr(types, "ReactionPaid", ())) else "✨")
        out.append((emo, r.count))
    return tuple(out)


def to_mine(m, cid) -> Mine:
    """A Telethon message you sent -> recap_stats.Mine."""
    kind = media_kind(m)
    f = m.file if m.media else None
    size = secs = 0
    if f is not None and kind not in ("link", "poll", "location", "contact", "dice", "game"):
        size = int(getattr(f, "size", 0) or 0)
        if kind in ("voice", "round", "video", "audio"):
            secs = int(getattr(f, "duration", 0) or 0)
    fwd = None
    if m.fwd_from:
        ent = None
        try:
            ent = m.forward.chat or m.forward.sender
        except Exception:
            pass
        fwd = name_of(ent) if ent else (m.fwd_from.from_name or "a hidden account")
    domains, mentions = set(), []
    try:
        for ent, txt in m.get_entities_text():
            if isinstance(ent, types.MessageEntityUrl):
                domains.add(domain_of(txt))
            elif isinstance(ent, types.MessageEntityTextUrl):
                domains.add(domain_of(ent.url))
            elif isinstance(ent, types.MessageEntityMention):
                mentions.append(txt.lower())
            elif isinstance(ent, types.MessageEntityMentionName):
                mentions.append(" ".join(txt.split()))
    except Exception:
        pass
    if kind == "link":
        url = getattr(getattr(m.media, "webpage", None), "url", None)
        if url:
            domains.add(domain_of(url))
    domains.discard("")
    sticker = (getattr(f, "emoji", "") or "") if kind == "sticker" else ""
    return Mine(to_local(m.date), cid, m.message or "", kind, size, secs, _reactions(m), fwd,
                bool(m.edit_date and not getattr(m, "edit_hide", False)), bool(m.reply_to), tuple(domains),
                tuple(mentions), sticker)


class _Scan:
    """Reads one span of years for every chat, into per-year YearResults."""

    def __init__(self, event, me, now, status, first_year, last_year, label):
        self.client, self.me, self.now = event.client, me, now
        self.event, self.label = event, label
        self.tz = now.tzinfo
        self.first, self.last = first_year, last_year  # first None = from your very first message
        since = datetime(first_year, 1, 1, tzinfo=self.tz) if first_year else None
        until = datetime(last_year + 1, 1, 1, tzinfo=self.tz) if last_year < now.year else None
        self.since = since.astimezone(timezone.utc) if since else None
        self.until = until.astimezone(timezone.utc) if until else None
        self.results, self.why, self.read = {}, None, 0
        self.prog = _Progress(status)
        self.skip = {event.id, status.id}
        self.entities = {}  # chat/user id -> entity, for avatars
        self.done = 0
        self.total = 1

    # DuoScan looks years up with .get()
    def get(self, year):
        if year > self.last or (self.first and year < self.first):
            return None
        res = self.results.get(year)
        if res is None:
            res = self.results[year] = YearResult(year)
        return res

    def _in(self, when_utc):
        return (not self.since or when_utc >= self.since) and (not self.until or when_utc < self.until)

    async def tick(self, text, force=False):
        await self.prog.show(text, self.read, 0.85 * self.done / max(1, self.total), force)

    def _stopped(self):
        if _RUN["stop"] and not self.why:
            self.why = "stopped"
        return self.why is not None

    async def run(self):
        plan = []
        async for d in self.client.iter_dialogs(ignore_migrated=True):
            ent = d.entity
            kind = _kind(ent)
            self.entities[d.id] = ent
            if kind is None:
                continue
            joined = getattr(ent, "date", None) if isinstance(ent, types.Channel) else None
            if joined and self._in(joined):
                res = self.get(to_local(joined).year)
                if res is not None:
                    res.joined["groups" if kind == "group" else "channels"] += 1
            if kind == "channel":
                continue
            if self.since and d.date and d.date < self.since:
                continue  # nothing in the period
            plan.append((d, kind))
        order = {"dm": 0, "group": 1, "bot": 2, "saved": 3, "mychannel": 4}
        plan.sort(key=lambda p: order[p[1]])
        self.total = len(plan)
        for i, (d, kind) in enumerate(plan, 1):
            if self._stopped():
                break
            title = "Saved Messages" if kind == "saved" else name_of(d.entity, "Chat")
            await self.tick(f"🎁 Reading your {self.label} · chat {i}/{len(plan)}: {title[:28]}")
            try:
                if kind == "mychannel":
                    await self._channel(d, title)
                else:
                    mine = await self._mine(d, kind, title)
                    if kind == "group" and not self._stopped():
                        await self._mentions(d, title)
                        if mine and isinstance(d.entity, types.Channel):
                            await self._group_sizes(d)
                    elif kind == "dm" and mine and not self._stopped():
                        await self._first_contact(d)
            except errors.FloodWaitError as e:
                self.why = f"Telegram asked to wait {e.seconds}s"
            except (errors.RPCError, ValueError) as e:
                LOGS.info(f"recap: skipped {title}: {e.__class__.__name__}")
            except Exception as e:  # one odd chat must not end the recap
                LOGS.warning(f"recap: skipped {title}: {e!r}")
            self.done = i
        if not self._stopped():
            await self._duos()
        complete = self.why is None
        if complete:  # empty years in the span are known to be empty
            lo = self.first or (min(self.results) if self.results else self.last)
            for y in range(lo, self.last + 1):
                self.get(y)
        stamp = self.now.isoformat()
        for res in self.results.values():
            res.complete, res.at = complete, stamp
        return self.results

    async def _mine(self, d, kind, title) -> int:
        cid, n = d.id, 0
        it = self.client.iter_messages(d.entity, from_user="me", offset_date=self.until, wait_time=WAIT)
        async for m in it:
            if self._stopped():
                break
            if self.since and m.date < self.since:
                break
            if m.action or (cid == self.event.chat_id and m.id in self.skip):
                continue
            res = self.get(to_local(m.date).year)
            if res is None:
                continue
            n += 1
            self.read += 1
            if kind == "saved":
                res.saved += 1
            elif kind == "bot":
                res.bots[cid] += 1
                res.chat(cid, title, "bot")
            else:
                res.chat(cid, title, kind)
                res.agg.add(to_mine(m, cid))
            if self.read % 300 == 0:
                await self.tick(f"🎁 Reading your {self.label} · chat {self.done + 1}/{self.total}: {title[:28]}")
        return n

    async def _mentions(self, d, title):
        it = self.client.iter_messages(d.entity, filter=types.InputMessagesFilterMyMentions, offset_date=self.until,
                                       limit=MENTION_CAP, wait_time=WAIT)
        async for m in it:
            if self._stopped() or (self.since and m.date < self.since):
                break
            res = self.get(to_local(m.date).year)
            if res is None:
                continue
            res.chat(d.id, title, "group")[3] += 1
            sid = m.sender_id
            if sid and sid != self.me.id:
                res.tagged_by(sid, name_of(m.sender, "Someone"))
                if m.sender is not None:
                    self.entities.setdefault(sid, m.sender)

    async def _id_before(self, ent, when_utc):
        msgs = await self.client.get_messages(ent, limit=1, offset_date=when_utc)
        return msgs[0].id if msgs else 0

    async def _group_sizes(self, d):
        """A supergroup's message ids count up, so a year's size is two lookups."""
        top = getattr(getattr(d, "message", None), "id", 0) or 0
        for y, res in self.results.items():
            row = res.chats.get(d.id)
            if not row or not res.agg.chats.get(d.id):
                continue
            start = datetime(y, 1, 1, tzinfo=self.tz).astimezone(timezone.utc)
            end = datetime(y + 1, 1, 1, tzinfo=self.tz).astimezone(timezone.utc)
            hi = top if end > datetime.now(timezone.utc) else await self._id_before(d.entity, end)
            lo = await self._id_before(d.entity, start)
            row[2] = max(hi - lo, res.agg.chats[d.id])

    async def _first_contact(self, d):
        """New people: your first message ever with them falls in the period."""
        first = await self.client.get_messages(d.entity, limit=1, reverse=True)
        if first and self._in(first[0].date):
            res = self.get(to_local(first[0].date).year)
            if res is not None:
                res.joined["people"] += 1

    async def _channel(self, d, title):
        it = self.client.iter_messages(d.entity, offset_date=self.until, limit=CHANNEL_CAP, wait_time=WAIT)
        async for m in it:
            if self._stopped() or (self.since and m.date < self.since):
                break
            if m.action:
                continue
            res = self.get(to_local(m.date).year)
            if res is None:
                continue
            res.chat(d.id, title, "channel")
            ch = res.channel(d.id)
            views = m.views or 0
            ch["posts"] += 1
            ch["views"] += views
            ch["fwds"] += m.forwards or 0
            ch["reacts"] += sum(c for _e, c in _reactions(m))
            if not ch["best"] or views > ch["best"][0]:
                ch["best"] = [views, snippet(m.message) or f"({media_kind(m) or 'post'})", to_local(m.date).isoformat()]

    async def _duos(self):
        mine = {}
        for res in self.results.values():
            for cid, n in res.agg.chats.items():
                row = res.chats.get(cid)
                if row and row[1] == "dm":
                    mine[cid] = mine.get(cid, 0) + n
        top = sorted(mine, key=lambda c: -mine[c])[:TOP_DUOS]
        for i, cid in enumerate(top, 1):
            ent = self.entities.get(cid)
            if ent is None or self._stopped():
                continue
            scan = DuoScan(cid, self)
            await self.prog.show(f"🎁 Reading both sides of your top chats · {i}/{len(top)}: {name_of(ent)[:28]}",
                                 self.read, 0.85 + 0.15 * (i - 1) / len(top))
            try:
                async for m in self.client.iter_messages(ent, offset_date=self.until, limit=DUO_CAP, wait_time=WAIT):
                    if self._stopped() or (self.since and m.date < self.since):
                        break
                    if not m.action:
                        scan.feed(bool(m.out), to_local(m.date))
            except errors.FloodWaitError as e:
                self.why = f"Telegram asked to wait {e.seconds}s"
            except (errors.RPCError, ValueError) as e:
                LOGS.info(f"recap: duo skipped {cid}: {e.__class__.__name__}")
            scan.finish()


# ───────────────────────────── the command ─────────────────────────────


async def _recap(event, opts):
    client = event.client
    now = now_local()
    me = await client.get_me()
    label = "all time" if opts["all"] else str(opts["year"] or now.year)
    status = await edit_or_reply(event, f"`🎁 Getting your {label} recap ready…`")

    if opts["all"]:
        meta = kv_get_json("RECAP_META", {}) or {}
        first = meta.get("first_year")
        years = list(range(first, now.year + 1)) if first else []
    else:
        first, years = None, [opts["year"] or now.year]
    have = {y: r for y in years if (r := _cached(y, now, opts["fresh"])) is not None}
    need = [y for y in years if y not in have]
    if opts["all"] and not first:
        spans = [(None, now.year)]
        await status.edit("`🎁 First all-time recap: reading your whole history. This one takes a while; finished "
                          "years are saved, so next time only this year is read.`")
    else:
        spans = _blocks(need)

    results, why, entities, read = dict(have), None, {}, 0
    for lo, hi in spans:
        scan = _Scan(event, me, now, status, lo, hi, label)
        got = await scan.run()
        entities.update(scan.entities)
        read += scan.read
        results.update(got)
        if scan.why:
            why = scan.why
        else:
            _save(got, now)
            active = [y for y, r in got.items() if r.agg.n or r.saved or r.bots]
            if lo is None and active:
                kv_set_json("RECAP_META", {"first_year": min(active)})
        if why:
            break
    if not entities:  # everything came from the cache: still need faces
        async for d in client.iter_dialogs(ignore_migrated=True):
            entities[d.id] = d.entity

    if opts["all"]:
        real = {y: r for y, r in results.items() if r.agg.n or r.saved or r.bots}
        if not real:
            return await status.edit("Nothing to recap yet.")
        total = merge_years(real.values())
        recap = Recap(total, label="all", me_name=name_of(me, "You"), username=me.username,
                      years={y: r.agg.n for y, r in real.items()}, now=now, partial=why)
    else:
        y = opts["year"] or now.year
        res = results.get(y) or YearResult(y)
        recap = Recap(res, label=str(y), me_name=name_of(me, "You"), username=me.username, now=now, partial=why)
    if recap.sent < 10:
        return await status.edit(f"Not enough messages for a {label} recap ({recap.sent} found)."
                                 + (f" ({why})" if why else ""))

    await status.edit("`🎨 Drawing your cards…`")
    assets = await _assets(client, me, recap, entities)
    tmp = tempfile.mkdtemp(dir=Config.TMP_DOWNLOAD_DIRECTORY)
    try:
        paths = await asyncio.get_running_loop().run_in_executor(None, render_all, recap, assets, tmp)
        here = opts["here"] or event.chat_id == me.id
        to = event.chat_id if here else "me"
        cached_at = None
        if not need and not opts["all"]:
            cached_at = have[years[0]].at
        caption = _caption(recap, why, cached_at)
        for i in range(0, len(paths), 10):
            chunk = paths[i:i + 10]
            cap = caption if i == 0 else ""
            await client.send_file(to, chunk if len(chunk) > 1 else chunk[0],
                                   caption=[cap] + [""] * (len(chunk) - 1) if len(chunk) > 1 else cap,
                                   parse_mode="html", reply_to=event.reply_to_msg_id if here and i == 0 else None)
        if here:
            await status.delete()
        else:
            await edit_delete(status, "`🎁 Your recap is in Saved Messages.`", 10)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _avatar(client, ent):
    try:
        data = await client.download_profile_photo(ent, file=bytes, download_big=False)
        return Image.open(BytesIO(data)).convert("RGB") if data else None
    except Exception:
        return None


async def _assets(client, me, recap, entities) -> Assets:
    ids = [p.id for p in recap.people(8)] + [g.id for g in recap.groups(6)] + [sid for sid, _n, _c in recap.taggers(3)]
    avatars = {}
    for cid in dict.fromkeys(ids):
        ent = entities.get(cid)
        if ent is not None:
            img = await _avatar(client, ent)
            if img is not None:
                avatars[cid] = img
    me_img = await _avatar(client, me)
    keys = needed_emojis(recap)
    emoji = await asyncio.get_running_loop().run_in_executor(None, fetch_emojis, keys)
    return Assets(avatars=avatars, me=me_img, emoji=emoji)


def fetch_emojis(keys) -> dict:
    """Emoji images (Noto, else Twemoji), cached on disk; missing ones are left out."""
    os.makedirs(EMOJI_DIR, exist_ok=True)
    out = {}
    for k in keys:
        name = "-".join(f"{ord(c):x}" for c in k)
        path = os.path.join(EMOJI_DIR, name + ".png")
        if not os.path.exists(path):
            noto = "_".join(f"{ord(c):x}" for c in k if c != "️")
            urls = [EMOJI_URLS[0].format(noto=noto), EMOJI_URLS[1].format(tw=name)]
            if "‍" in k:
                urls.append(EMOJI_URLS[1].format(tw="-".join(f"{ord(c):x}" for c in k[0] + "️" + k[1:])))
            data = None
            for url in urls:
                try:
                    r = requests.get(url, timeout=8)
                    if r.ok and r.content[:8] == b"\x89PNG\r\n\x1a\n":
                        data = r.content
                        break
                except Exception:
                    continue
            if not data:
                continue
            with open(path, "wb") as fh:
                fh.write(data)
        try:
            out[k] = Image.open(path).convert("RGBA")
        except Exception:
            pass
    return out


def _caption(r: Recap, why, cached_at) -> str:
    people, groups = r.counts()
    head = "Your Telegram, all time" if r.all_time else f"Your {r.label} on Telegram"
    lines = [f"🎁 <b>{head}</b>",
             f"💬 {r.sent:,} messages to {people:,} people and {groups:,} groups, on {r.active_days():,} days"]
    days, start = r.streak()
    if days >= 2:
        lines.append(f"🔥 Longest streak: {days:,} days, from {nice_date(start, year=r.all_time)}")
    top = r.people(3)
    if top:
        lines.append("👥 " + ", ".join(f"{esc(p.name)} ({compact(p.duo.total if p.duo else p.mine)})" for p in top))
    gs = r.groups(2)
    if gs:
        lines.append("🏘 " + ", ".join(f"{esc(g.name)} ({compact(g.mine)})" for g in gs))
    lines.append(f"⏰ Most active at {hour_label(r.busiest_hour())}, on {WEEKDAYS[r.busiest_weekday()]}s")
    title, why_p = r.persona()
    lines.append(f"🏷 <b>{esc(title)}</b>: {esc(why_p)}")
    if r.a.reacts:
        lines.append(f"❤️ {r.a.reacts:,} reactions on your messages")
    new = r.res.joined.get("people")
    if new and not r.all_time:
        lines.append(f"🤝 {new:,} new people")
    if r.all_time and r.years:
        y, n = r.busiest_year()
        lines.append(f"📈 Biggest year: {y} ({n:,} messages)")
    if why:
        lines.append(f"⚠️ Partial ({esc(why)}): only what was read is shown.")
    if cached_at:
        try:
            lines.append(f"<i>Saved at {datetime.fromisoformat(cached_at):%H:%M}. .recap -fresh reads again.</i>")
        except ValueError:
            pass
    out = "\n".join(lines)
    return out if len(out) <= 1020 else out[:1017] + "…"
