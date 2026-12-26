# Chat Wrapped: a Spotify-Wrapped-style recap of a chat, or of all your chats. No AI.
#
#   .wrapped                 this chat, last 5,000 messages
#   .wrapped 50k             last 50,000 messages (k = thousand, up to 1,000,000)
#   .wrapped 2026            one year      · 30d / 12w / 6m / 1y: a recent period
#   .wrapped full            the whole history of this chat (up to 1,000,000 messages)
#   .wrapped -all [range]    every chat at once: your DMs and groups (channels and bots skipped);
#                            the range defaults to this year. The cards go to Saved Messages
#                            (they show who you talk to), forward them from there.
#   .wrapped (reply)         one person's wrapped in this chat
#   .wrapped stop            stop a run that is still reading; it shows what it read so far
#
# Messages are streamed into wrapped_card.ChatStats, which only keeps counters, so
# memory stays flat at any size. Reading is paced to stay under Telegram's limits
# (roughly 15-25K messages a minute); progress and the time left are shown while it
# reads. One run at a time.

import asyncio
import os
import shutil
import tempfile
import time
from datetime import timezone

from telethon import errors, types

from userbot import catub

from ..Config import Config
from ..core.logger import logging
from ..core.managers import edit_delete, edit_or_reply
from ..helpers.functions.kittychat import esc, media_kind, name_of
from ..helpers.functions.kittytime import now_local, to_local
from ..helpers.functions.wrapped_card import (
    MAX_MESSAGES,
    ChatStats,
    WrappedMsg,
    compact,
    fmt_dur,
    parse_scope,
    render_awards,
    render_overview,
)

plugin_category = "fun"
LOGS = logging.getLogger(__name__)

PER_CHAT_CAP = 150_000  # every-chat mode: most messages read from one chat
PROGRESS_EVERY = 4.0  # seconds between status edits
SERVICE_IDS = (777000,)  # Telegram's own notifications account
_RUN = {"busy": False, "stop": False}


@catub.cat_cmd(
    pattern=r"wrapped(?:\s+([\s\S]+))?$",
    command=("wrapped", plugin_category),
    info={
        "header": "Chat Wrapped: recap cards for this chat, one person, or all your chats.",
        "description": (
            "Reads the history and sends two cards. The first has messages, words, streaks, a timeline, peak "
            "hours, weekdays, top words and fun facts. The second has awards: fastest replier, the ghost, night "
            "owl, early bird, conversation starter, comedian, double texter, novelist, voice note star, crowd "
            "favourite and more, plus the best duo and the most loved message. With -all it reads every DM and "
            "group you're in (not channels or bots) and shows your top chats and your people: who starts the "
            "conversations and who answers faster; those cards go to Saved Messages. Reply to someone for their own wrapped in this chat. Reading "
            "is about 15-25K messages a minute; it shows progress and the time left, and .wrapped stop ends it "
            "early with what it read. Everything is computed on the bot, no AI."
        ),
        "options": {
            "(nothing)": "last 5,000 messages of this chat",
            "<n> / <n>k": "last n messages: 20000, 50k, 1000k (up to 1,000,000)",
            "<year>": "one year: 2026",
            "<n>d / <n>w / <n>m / <n>y": "a recent period: 30d, 12w, 6m, 1y",
            "full": "the whole history of this chat",
            "-all [range]": "every chat at once; range as above, default this year",
            "stop": "stop the run that is reading",
        },
        "usage": ["{tr}wrapped [range]", "{tr}wrapped [range]  (reply to a user)", "{tr}wrapped -all [range]",
                  "{tr}wrapped stop"],
        "examples": ["{tr}wrapped", "{tr}wrapped 50k", "{tr}wrapped 2026", "{tr}wrapped full", "{tr}wrapped -all",
                     "{tr}wrapped -all 30d"],
    },
)
async def wrapped_cmd(event):
    "Chat recap cards."
    arg = (event.pattern_match.group(1) or "").strip()
    if arg.lower() == "stop":
        if not _RUN["busy"]:
            return await edit_delete(event, "`No wrapped is running.`", 5)
        _RUN["stop"] = True
        return await edit_delete(event, "`Stopping… the cards come from what was read so far.`", 6)
    if _RUN["busy"]:
        return await edit_delete(event, "`A wrapped is already running. .wrapped stop ends it.`", 8)
    scope = parse_scope(arg, now_local())
    if scope.error:
        return await edit_delete(event, f"`{scope.error}`\nSee `.help wrapped`.", 10)
    _RUN.update(busy=True, stop=False)
    try:
        if scope.every_chat:
            await _wrapped_everywhere(event, scope)
        else:
            await _wrapped_chat(event, scope)
    finally:
        _RUN.update(busy=False, stop=False)


# ───────────────────────────── reading ─────────────────────────────


def _utc(dt):
    return dt.astimezone(timezone.utc) if dt else None


def _to_wrapped(m, sid) -> WrappedMsg:
    kind = media_kind(m)
    voice = 0
    if kind in ("voice", "round"):
        voice = int(getattr(getattr(m, "file", None), "duration", 0) or 0)
    reactions = ()
    res = getattr(getattr(m, "reactions", None), "results", None)
    if res:
        reactions = tuple((getattr(r.reaction, "emoticon", "") or "", r.count) for r in res)
    return WrappedMsg(sid, to_local(m.date), m.message or "", kind, reactions, voice)


class _Progress:
    """Rate-limited status edits with speed and time left."""

    def __init__(self, status):
        self.status = status
        self.t0 = time.monotonic()
        self.last = 0.0

    async def show(self, text: str, read: int, done_frac: float = None):
        now = time.monotonic()
        if now - self.last < PROGRESS_EVERY:
            return
        self.last = now
        rate = read / max(now - self.t0, 0.001)
        line = f"{text}\n{compact(read)} read · {rate:,.0f}/s"
        if done_frac and 0.02 < done_frac < 1:
            left = (now - self.t0) * (1 - done_frac) / done_frac
            line += f" · {done_frac * 100:.0f}% · ~{fmt_dur(left)} left"
        line += "\n.wrapped stop to finish early"
        try:
            await self.status.edit(f"`{line}`")
        except errors.FloodWaitError:
            self.last = now + 30
        except Exception:
            pass


async def _read_chat(client, entity, scope, stats, names, me_id, *, limit, skip_ids=(), from_user=None,
                     on_progress=None) -> tuple:
    """Feed one chat into stats, newest first. Returns (messages read, why it stopped early or None)."""
    since, until = _utc(scope.since), _utc(scope.until)
    it = client.iter_messages(entity, limit=limit, offset_date=until, from_user=from_user,
                              wait_time=0.25 if (limit or MAX_MESSAGES) > 3000 else 0)
    read = 0
    try:
        async for m in it:
            if _RUN["stop"]:
                return read, "stopped"
            if since and m.date < since:
                break
            if m.id in skip_ids or getattr(m, "action", None):
                continue
            sid = m.sender_id or getattr(m.peer_id, "channel_id", 0) or 0
            name = names.get(sid)
            if name is None:
                name = names[sid] = "You" if sid == me_id else name_of(m.sender, f"User {str(sid)[-4:]}")
            stats.add(_to_wrapped(m, sid), name)
            read += 1
            if on_progress and read % 200 == 0:
                await on_progress(read, it, m)
    except errors.FloodWaitError as e:
        return read, f"Telegram asked to wait {e.seconds}s"
    return read, None


def _done_frac(scope, read, it, m):
    """How far a single-chat read is (for the time left), or None."""
    if scope.since and m is not None:
        end = scope.until or now_local()
        span = (end - scope.since).total_seconds()
        return (end - to_local(m.date)).total_seconds() / span if span > 0 else None
    total = getattr(it, "total", None)
    target = min(scope.limit, total) if total else scope.limit
    return read / target if target else None


# ───────────────────────────── one chat ─────────────────────────────


async def _wrapped_chat(event, scope):
    reply = await event.get_reply_message()
    person = await reply.get_sender() if reply and reply.sender_id else None
    chat = await event.get_chat()
    me = await event.client.get_me()
    chat_name = name_of(chat, "Chat")
    stats = ChatStats(title=name_of(person) if person else chat_name, me_id=me.id, solo=bool(person))
    stats.start_chat(event.chat_id, chat_name, is_dm=isinstance(chat, types.User))

    who = f" from {name_of(person)}" if person else ""
    status = await edit_or_reply(event, f"`📖 Reading {scope.label}{who}…`")
    prog = _Progress(status)

    async def tick(read, it, m):
        await prog.show(f"📖 Reading {scope.label}{who}…", read, _done_frac(scope, read, it, m))

    read, why = await _read_chat(event.client, chat, scope, stats, {}, me.id, limit=scope.limit,
                                 skip_ids={event.id, status.id}, from_user=person, on_progress=tick)
    stats.finish()
    if stats.total < 20:
        return await status.edit("Not enough messages for a recap (need at least 20)." + (f" ({why})" if why else ""))
    sub = f"· {scope.label} · {compact(stats.total)} msgs" + (f" in {chat_name}" if person else "")
    await _send(event, status, stats, sub, _caption(stats, scope, why, person is not None))


# ───────────────────────────── every chat ─────────────────────────────


def _skip_dialog(d) -> bool:
    ent = d.entity
    if isinstance(ent, types.User):
        return ent.bot or ent.deleted or ent.is_self or ent.id in SERVICE_IDS
    if isinstance(ent, types.Channel):
        return not ent.megagroup  # broadcast channel
    return not isinstance(ent, types.Chat)


async def _wrapped_everywhere(event, scope):
    client = event.client
    status = await edit_or_reply(event, f"`🌍 Finding your chats ({scope.label})…`")
    me = await client.get_me()
    since = _utc(scope.since)
    dialogs = []
    async for d in client.iter_dialogs():
        if _skip_dialog(d):
            continue
        if since and d.date and d.date < since and not d.pinned:
            continue  # nothing new in the period
        dialogs.append(d)
    if not dialogs:
        return await status.edit("No chats with messages in that period.")

    stats = ChatStats(title="Your Telegram", me_id=me.id, multi=True)
    names, total, why = {}, 0, None
    prog = _Progress(status)
    own = {event.id, status.id}  # the command and status messages, in the chat it was typed in
    for i, d in enumerate(dialogs, 1):
        ent = d.entity
        is_dm = isinstance(ent, types.User)
        title = name_of(ent, "Chat")
        stats.start_chat(d.id, title, is_dm=is_dm, partner=ent.id if is_dm else None)
        budget = min(PER_CHAT_CAP, scope.limit - total)

        async def tick(read, it, m, i=i, title=title):
            await prog.show(f"🌍 Chat {i}/{len(dialogs)}: {title[:30]}", total + read, (i - 1) / len(dialogs))

        try:
            read, why = await _read_chat(client, ent, scope, stats, names, me.id, limit=budget,
                                         skip_ids=own if d.id == event.chat_id else (), on_progress=tick)
        except (errors.ChannelPrivateError, errors.ChatAdminRequiredError, errors.ChannelInvalidError) as e:
            LOGS.info(f"wrapped -all: skipped {title}: {e.__class__.__name__}")
            continue
        total += read
        if why or total >= scope.limit:
            why = why or f"stopped at the {compact(scope.limit)}-message limit"
            break
        await prog.show(f"🌍 Chat {i}/{len(dialogs)}: {title[:30]}", total, i / len(dialogs))
    stats.finish()
    if stats.total < 20:
        return await status.edit("Not enough messages for a recap (need at least 20).")
    sub = f"· {scope.label} · {compact(stats.total)} msgs · {stats.active_chats()} chats"
    private = event.chat_id != me.id  # who you talk to is private: deliver to Saved Messages
    await _send(event, status, stats, sub, _caption(stats, scope, why, False), to="me" if private else None)


# ───────────────────────────── output ─────────────────────────────


async def _send(event, status, stats, subtitle, caption, to=None):
    """Render and send the cards (to the chat, or `to`, e.g. 'me' for Saved Messages)."""
    await status.edit("`🎨 Drawing the cards…`")
    tmp = tempfile.mkdtemp(dir=Config.TMP_DOWNLOAD_DIRECTORY)
    try:
        loop = asyncio.get_running_loop()
        files = [await loop.run_in_executor(None, render_overview, stats, os.path.join(tmp, "wrapped.jpg"), subtitle)]
        awards = await loop.run_in_executor(None, render_awards, stats, os.path.join(tmp, "awards.jpg"), subtitle)
        if awards:
            files.append(awards)
        await event.client.send_file(
            to or event.chat_id,
            files if len(files) > 1 else files[0],
            caption=[caption] + [""] * (len(files) - 1) if len(files) > 1 else caption,
            parse_mode="html",
            reply_to=None if to else event.reply_to_msg_id,
        )
        if to:
            await edit_delete(status, "`🎁 Your wrapped is in Saved Messages.`", 8)
        else:
            await status.delete()
    except Exception as e:
        LOGS.exception("wrapped failed")
        await edit_delete(status, f"Wrapped failed: `{e}`", 10)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _caption(stats, scope, why, solo) -> str:
    """HTML caption (Telegram's limit is 1024 characters)."""
    bd, bd_n = stats.busiest_day()
    title = "Your Telegram" if stats.multi else stats.title
    lines = [
        f"🎁 <b>{esc(title)} — Wrapped</b> · {esc(scope.label)}",
        f"💬 {stats.total:,} messages · {stats.words_total:,} words · {len(stats.days)} active days",
    ]
    if stats.multi:
        lines.append(f"📤 You sent {stats.mine:,} · 📥 got {stats.total - stats.mine:,} · {stats.active_chats()} chats")
        top = sorted((r for r in stats.chats.values() if r.total), key=lambda r: r.total, reverse=True)[:3]
        lines.append("🏆 " + ", ".join(f"{esc(r.title)} ({compact(r.total)})" for r in top))
    elif not solo:
        top = sorted(stats.people.items(), key=lambda kv: kv[1].msgs, reverse=True)[:3]
        lines.append("🏆 " + ", ".join(f"{esc(p.name)} ({compact(p.msgs)})" for _s, p in top))
    lines.append(
        f"🔥 Streak {stats.streak()} days · ⏰ peak {stats.busiest_hour():02d}:00" + (f" · 📅 {bd:%d %b} ({bd_n:,})" if bd else "")
    )
    emojis = " ".join(e for e, _ in stats.emojis.most_common(8))
    if emojis:
        lines.append(f"😂 {emojis}")
    words = ", ".join(w for w, _ in stats.words.most_common(8))
    if words:
        lines.append(f"🔤 {esc(words)}")
    awards = stats.awards()
    if awards:
        lines.append("🏅 " + " · ".join(f"{t}: {esc(stats.name(s))}" for t, s, _d in awards[:4]))
    duo = None if stats.multi else stats.best_duo()
    if duo:
        (a, b), n = duo
        lines.append(f"💞 Best duo: {esc(stats.name(a))} & {esc(stats.name(b))} ({n:,})")
    if stats.loved[0] >= 3:
        n, sid, snippet, _when, _chat = stats.loved
        lines.append(f"❤️ Most loved: “{esc(snippet[:70])}” by {esc(stats.name(sid))} ({n:,})")
    if why:
        lines.append(f"<i>Partial: {esc(why)}.</i>")
    out = ""
    for line in lines:  # whole lines only, under the limit
        if len(out) + len(line) + 1 > 1020:
            break
        out += line + "\n"
    return out.strip()

