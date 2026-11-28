# Your second brain: save anything, ask about it later, get reminded on time.
#
#   .remember <text>               save a thought            (.remember Etsub's birthday is Tahsas 12)
#   .remember [note]   (reply)     save someone's message    (reply to your boss: .remember do this by nov 30)
#   .save / .note                  same command as .remember, other names
#   .recall <question>             ask your memories          (.recall what did my boss ask me to do?)
#   .mem ...                       list / show / del / due / remind / people / rel / auto / ai / reindex / export
#
# Every memory gets an AI summary, category, tags, people and dates (with failover
# NVIDIA -> Groq -> OpenRouter -> Mistral, and plain rules when every AI is down),
# is indexed for meaning (embeddings) and keywords, and deadlines / events /
# birthdays get reminders as Telegram scheduled messages in Saved Messages.
# The engine lives in helpers/functions/brain_core.py (pipelines explained there).
#
# Privacy: outside Saved Messages and your log group, the command is deleted at once
# and the result goes to Saved Messages, so nobody in the chat sees your memories.
# "-p" keeps a memory away from every AI (keyword search only). The old owner notes
# for the AI chat (.ask / auto-reply) still work with ".remember -ai <topic> <note>".
import asyncio
import contextlib
import io
import os
import re
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telethon import events
from telethon.tl import types

from userbot import BOTLOG_CHATID, catub

from ..Config import Config
from ..ai_assistant.embeddings import embedding_status
from ..ai_assistant.router import KNOWN, provider_of, split_order
from ..ai_assistant.state import ai_state
from ..core.logger import logging
from ..core.managers import edit_delete, edit_or_reply
from ..helpers.functions import brain_core as brain
from ..helpers.functions import brain_store as store
from ..helpers.functions.brain_dates import ADDIS_TZ, find_when, fmt_day, fmt_when
from ..helpers.functions.kittychat import describe, esc, media_kind, message_link, name_of
from ..helpers.functions.kittytime import split_when
from ..sql_helper import owner_notes_sql as notes_sql
from ..sql_helper.kitty_kv_sql import kv_get, kv_get_json, kv_set, kv_set_json

plugin_category = "utils"
LOGS = logging.getLogger(__name__)

BACKFILL_MINUTES = 15
PLANNER_HOURS = 6
_ON = ("on", "yes", "true", "1", "enable")
_OFF = ("off", "no", "false", "0", "disable")
_sched = None
_save_slots = None
_auto = None  # cached .mem auto flag


def _h() -> str:
    return Config.COMMAND_HAND_LER


def _slots() -> asyncio.Semaphore:
    global _save_slots
    if _save_slots is None:
        _save_slots = asyncio.Semaphore(2)
    return _save_slots


def _auto_on() -> bool:
    global _auto
    if _auto is None:
        _auto = (kv_get("BRAIN_AUTO") or "off") == "on"
    return _auto


def _private_place(event) -> bool:
    """Saved Messages or the bot log group: safe to show memories in place."""
    places = {catub.uid}
    with contextlib.suppress(TypeError, ValueError):
        places.add(int(BOTLOG_CHATID))
    return event.chat_id in places


async def _begin(event, status: str):
    """Hide the command outside private places; otherwise show a status line. Returns private flag."""
    if _private_place(event):
        with contextlib.suppress(Exception):
            await event.edit(status)
        return True
    with contextlib.suppress(Exception):
        await event.delete()
    return False


async def _show(event, private: bool, text: str):
    if private:
        return await edit_or_reply(event, text, parse_mode="html", link_preview=False)
    return await event.client.send_message("me", text, parse_mode="html", link_preview=False)


def _parse_id(raw: str):
    m = re.fullmatch(r"#?(?:mem)?(\d+)", (raw or "").strip().lower())
    return int(m.group(1)) if m else None


# ───────────────────────────── capture ─────────────────────────────


async def _sender_of(msg):
    """(id, name) of who wrote msg; forwarded messages give the original author. (None, None) = you."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd:
        peer = getattr(fwd, "from_id", None)
        uid = getattr(peer, "user_id", None)
        if uid and uid == catub.uid:
            return None, None
        name = getattr(fwd, "from_name", None)
        if not name and peer is not None:
            with contextlib.suppress(Exception):
                name = name_of(await msg.client.get_entity(peer), None)
        return uid, name or "someone (forwarded)"
    if msg.out:
        return None, None
    sender = await msg.get_sender()
    return getattr(sender, "id", None), name_of(sender, "someone")


async def _message_text(msg, private: bool):
    """(text, media kind, came from a transcript) for a message; voice notes are transcribed."""
    kind = media_kind(msg)
    text = (msg.message or "").strip()
    if kind in ("voice", "audio", "round") and not private:
        path = None
        try:
            path = await msg.client.download_media(msg, Config.TEMP_DIR)
            spoken = await brain.transcribe(path)
        except Exception as e:
            LOGS.warning(f"remember: transcription failed: {e}")
            spoken = None
        finally:
            if path and os.path.exists(path):
                with contextlib.suppress(OSError):
                    os.remove(path)
        if spoken:
            return (f"{spoken}\n{text}".strip(), kind, True)
    if kind and not text:
        text = describe(msg, 300)
    return text, kind, False


async def capture_message(event, msg, note: str, private: bool, source: str) -> brain.Capture:
    """Turn a Telegram message (+ the owner's note) into a Capture."""
    chat = await event.get_chat()
    sender_id, sender_name = await _sender_of(msg)
    text, kind, spoken = await _message_text(msg, private)
    # no chat name for Saved Messages, or for a private chat with the sender themselves
    same_pm = isinstance(chat, types.User) and (chat.is_self or chat.id == sender_id)
    return brain.Capture(
        text=text, note=note, source="voice" if spoken else ("forward" if msg.fwd_from else source),
        chat_id=event.chat_id, chat_title=None if same_pm else name_of(chat, None), msg_id=msg.id,
        msg_date=msg.date, link=message_link(chat, msg.id), sender_id=sender_id, sender_name=sender_name,
        media=kind, private=private,
    )


# ───────────────────────────── output ─────────────────────────────


def _item_line(row: dict, with_from=True) -> str:
    icon = brain.ICONS.get(row.get("category"), "📝")
    line = f"<code>#{row['id']}</code> {icon} <b>{esc((row.get('title') or '')[:70])}</b>"
    bits = []
    if with_from and row.get("sender_name"):
        bits.append(esc(row["sender_name"]))
    bits.append("🕒 " + brain.item_day(row))
    if row.get("due_at"):
        bits.append("📅 " + brain.describe_due(row))
    return line + " — " + " · ".join(bits)


def _save_card(res: brain.SaveResult, persona_saved: bool) -> str:
    it = res.item
    icon = brain.ICONS.get(it.get("category"), "📝")
    head = "Saved" if res.created else "Updated"
    lines = [f"🧠 <b>{head}</b> <code>#{it['id']}</code> · {icon} {esc(it.get('category'))}", f"<b>{esc(it.get('title'))}</b>"]
    if it.get("summary"):
        lines.append(esc(it["summary"][:400]))
    where = []
    if it.get("sender_name"):
        where.append(f"👤 {esc(it['sender_name'])}")
    if it.get("chat_title"):
        where.append(f"💬 {esc(it['chat_title'])}")
    if it.get("media"):
        where.append(f"📎 {esc(it['media'])}{' (transcribed)' if it.get('source') == 'voice' else ''}")
    if where:
        lines.append(" · ".join(where))
    if it.get("due_at"):
        lines.append(f"📅 {esc(it.get('due_kind') or 'date')}: <b>{esc(brain.describe_due(it))}</b>")
    if res.reminders:
        lines.append("⏰ " + " · ".join(esc(fmt_when(f, True)) for f, _ in res.reminders))
    elif it.get("due_at") and not it.get("recur"):
        lines.append("⏰ <i>no reminder: that time has passed</i>")
    if it.get("tags"):
        lines.append("🏷 " + esc(", ".join(it["tags"][:8])))
    if res.learned:
        lines.append("✨ learned: " + esc(", ".join(res.learned)))
    if it.get("private"):
        foot = "🔒 private: kept away from every AI (keyword search only)"
    elif res.provider == "rules":
        foot = "⚠️ saved without AI (all AIs unavailable); it gets enriched automatically later"
    else:
        foot = f"understood by {brain.pretty_provider(res.provider)}" + (" · searchable by meaning" if res.embedded else " · meaning index pending")
    if persona_saved:
        foot += " · also an AI-chat note"
    lines.append(f"<i>{esc(foot)}</i>")
    lines.append(f"<i>{_h()}mem del {it['id']} to undo · {_h()}mem show {it['id']}</i>")
    return "\n".join(lines)


def _recall_card(res: brain.RecallResult) -> str:
    q = esc(res.question[:120])
    if not res.items:
        return f"🧠 <b>{q}</b>\n\n🤷 Nothing saved about that yet.\n<i>Save things with {_h()}remember (reply or text).</i>"
    by_id = {r["id"]: r for r in res.items}
    private = [r for r in res.items[:5] if r.get("private")]
    if res.answer:
        lines = [f"🧠 <b>{q}</b>", "", esc(res.answer)]
        shared = [r["id"] for r in res.items if not r.get("private")]
        cited = [i for i in brain.cited_ids(res.answer) if i in by_id] or shared[:3]
        lines += ["", "📎 <b>Sources</b>"]
        for i in cited[:6]:
            row = by_id[i]
            line = _item_line(row)
            if row.get("link"):
                line += f' · <a href="{esc(row["link"])}">open</a>'
            lines.append(line)
        if private:
            lines += ["", "🔒 <b>Private matches</b> (not shown to the AI)"]
            for row in private:
                lines.append(_item_line(row))
                lines.append(f"   {esc((row.get('raw_text') or '')[:180])}")
        foot = f"answered by {brain.pretty_provider(res.provider)}"
    else:
        only_private = all(r.get("private") for r in res.items[:6])
        why = "Private memories are never shown to an AI" if only_private else "No AI available right now"
        lines = [f"🔎 <b>{q}</b>", f"<i>{why}, so here is what matches best:</i>", ""]
        for row in res.items[:6]:
            line = _item_line(row)
            if row.get("link"):
                line += f' · <a href="{esc(row["link"])}">open</a>'
            lines.append(line)
            detail = row.get("raw_text") if row.get("private") else row.get("summary")
            if detail:
                lines.append(f"   {esc(detail[:180])}")
        foot = "keyword + meaning search" if res.used_vector else "keyword search"
    if res.total_matches > len(res.items[:12]):
        foot += f" · {res.total_matches} matches, best ones used"
    lines.append(f"\n<i>{esc(foot)}</i>")
    return "\n".join(lines)


# ───────────────────────────── .remember ─────────────────────────────


REMEMBER_NAMES = ("remember", "save", "note")  # three names, one command (registered below)


def _remember_info(name: str) -> dict:
    """.help text for one of the names; usage and examples use the name that was looked up."""
    others = " and ".join(f".{n}" for n in REMEMBER_NAMES if n != name)
    cmd = "{tr}" + name
    return {
        "header": f"Save anything to your second brain: a thought, or someone's message. Same as {others}.",
        "description": (
            "Reply to a message to save it (with who sent it, where, when, and a link). Add a note after the "
            "command and it is saved together with the message: the note wins for dates, so replying to your "
            "boss with '.remember I need to do this on november 30' gives a Nov 30 deadline. Without a reply, "
            "the text itself is saved. The AI writes a title and summary, picks a category, tags, the people "
            "(and relations like 'my boss Biruk') and the date; deadlines, events and birthdays get reminders "
            "in Saved Messages (they show in .reminders). Voice notes are transcribed. Dates in English or "
            "Amharic and Ethiopian months work ('Tahsas 12', 'ነገ', 'by friday 5pm'). If every AI is down it "
            "still saves (rules), and the AI fills it in later. Re-saving the same message updates it. "
            "Outside Saved Messages the command disappears and the result goes to Saved Messages."
        ),
        "flags": {
            "-p": "private: never sent to any AI, keyword search only",
            "-ai": f"also keep it as an owner note for the AI chat (.ask, auto-reply): .{name} -ai <topic> <note>",
        },
        "usage": [f"{cmd} <text>", f"{cmd} [note]  (reply)", f"{cmd} -p <text>", f"{cmd} -ai <topic> <note>"],
        "examples": [
            f"{cmd} Etsub's birthday is Tahsas 12",
            f"{cmd} I need to do this on november 30  (reply to your boss)",
            f"{cmd}  (reply to a voice note)",
            f"{cmd} -p wifi password is ...",
            f"{cmd} -ai John prefers WhatsApp, not calls",
        ],
    }


async def remember_cmd(event):
    "Save a memory."
    raw = (event.pattern_match.group(1) or "").strip()
    private = persona = False
    while True:
        m = re.match(r"^(-p|--private|-ai)\b\s*", raw)
        if not m:
            break
        private |= m.group(1) in ("-p", "--private")
        persona |= m.group(1) == "-ai"
        raw = raw[m.end():]
    if re.match(r"^delete\s+\S", raw):  # old command: .remember delete <topic>
        return await _legacy_delete(event, raw.split(None, 1)[1].strip())
    reply = await event.get_reply_message()
    if not raw and not reply:
        return await edit_delete(event, f"`Reply to a message or write something: {_h()}remember <text>`", 8)

    in_private = await _begin(event, "🧠 Saving…")
    persona_topic = None
    try:
        async with _slots():
            if persona:
                parts = raw.split(None, 1)
                if len(parts) < 2:
                    return await _show(event, in_private, f"Usage: <code>{_h()}remember -ai &lt;topic&gt; &lt;note&gt;</code>")
                persona_topic = parts[0]
                ai_state.add_owner_note(parts[0], parts[1])
                ai_state.reload_owner_notes()
            if reply:
                cap = await capture_message(event, reply, raw, private, "reply")
            else:
                chat = await event.get_chat()
                cap = brain.Capture(
                    text=raw, source="text", msg_date=datetime.now(timezone.utc), private=private,
                    chat_title=None if event.chat_id == catub.uid else name_of(chat, None),
                )
            cap.persona_topic = persona_topic
            res = await brain.save_memory(cap, event.client)
    except Exception as e:
        LOGS.exception("remember failed")
        return await _show(event, in_private, f"❌ Couldn't save: <code>{esc(str(e)[:300])}</code>")
    await _show(event, in_private, _save_card(res, bool(persona_topic)))



for _name in REMEMBER_NAMES:
    catub.cat_cmd(
        pattern=rf"{_name}(?:\s+([\s\S]+))?$",
        command=(_name, plugin_category),
        info=_remember_info(_name),
    )(remember_cmd)

async def _legacy_delete(event, topic: str):
    removed = ai_state.delete_owner_note(topic)
    row = None
    with contextlib.suppress(Exception):
        await brain.ensure_ready()
        found = await asyncio.to_thread(store.find_by_persona_topic, topic)
        if found:
            row = await brain.delete_memory(found["id"], event.client)
    if removed or row:
        return await edit_delete(event, f"🗑 Deleted note `{topic}`.", 6)
    await edit_delete(event, f"No note called `{topic}`.", 6)


# ───────────────────────────── .recall ─────────────────────────────


@catub.cat_cmd(
    pattern=r"recall(?:\s+([\s\S]+))?$",
    command=("recall", plugin_category),
    info={
        "header": "Ask your second brain a question.",
        "description": (
            "Searches everything saved with .remember by meaning and by keywords, understands people by name "
            "or relation ('my boss', 'my girlfriend'), time ('this week', 'yesterday') and categories, then the "
            "AI answers from the best matches only, with [#id] sources and links to the original messages. "
            "Works the same with thousands of memories: only the top matches are read by the AI. With no AI "
            "available you get the best matches instead. Reply to a message to find memories about it."
        ),
        "usage": ["{tr}recall <question>", "{tr}recall  (reply)"],
        "examples": [
            "{tr}recall when is my girlfriend's birthday?",
            "{tr}recall what did my boss tell me to do?",
            "{tr}recall what do I have this week",
            "{tr}recall what did Biruk say about the report",
        ],
    },
)
async def recall_cmd(event):
    "Ask your memories."
    question = (event.pattern_match.group(1) or "").strip()
    if not question:
        reply = await event.get_reply_message()
        question = (reply.message or "").strip()[:300] if reply else ""
    if not question:
        return await edit_delete(event, f"`Ask something: {_h()}recall when is Etsub's birthday?`", 8)
    in_private = await _begin(event, "🧠 Thinking…")
    try:
        res = await brain.recall(question)
    except Exception as e:
        LOGS.exception("recall failed")
        return await _show(event, in_private, f"❌ Recall failed: <code>{esc(str(e)[:300])}</code>")
    await _show(event, in_private, _recall_card(res))


# ───────────────────────────── .mem ─────────────────────────────


@catub.cat_cmd(
    pattern=r"(?:mem|rememberlist)(?:\s+([\s\S]+))?$",
    command=("mem", plugin_category),
    info={
        "header": "Manage your second brain (memories saved with .remember).",
        "description": (
            "Overview, lists, agenda, reminders, people and the AI setup. Memories saved while the AI was "
            "down are enriched and indexed automatically every 15 minutes; yearly dates (birthdays) get "
            "new reminders every year by themselves."
        ),
        "options": {
            "(nothing)": "overview: counts, what's coming up, AI health",
            "list [category|name] [page]": "newest memories, e.g. list task, list Biruk",
            "show <id>": "everything about one memory",
            "del <id>": "delete a memory and its reminders",
            "due [days]": "deadlines, events and birthdays coming up (30 days by default)",
            "remind <id> <when>": "add your own reminder: remind 12 tomorrow 9am",
            "people": "people it knows and their relations",
            "rel <name> <relation>": "teach a relation: rel Biruk boss (or reply: rel boss)",
            "forget <name>": "remove a person it learned (memories stay)",
            "auto on / off": "also save what you forward to Saved Messages, and notes there with #kb",
            "ai [order]": "AI status, or set the order: ai groq:qwen/qwen3.8-27b,nvidia,openrouter",
            "reindex": "enrich and index anything still pending, now",
            "export": "all memories as a JSON file in Saved Messages",
            "import": "copy the old owner notes in (done once automatically)",
        },
        "usage": ["{tr}mem", "{tr}mem <option>"],
        "examples": ["{tr}mem due", "{tr}mem list birthday", "{tr}mem rel Etsub girlfriend", "{tr}mem remind 12 friday 8am"],
    },
)
async def mem_cmd(event):
    "Manage memories."
    raw = (event.pattern_match.group(1) or "").strip()
    if event.raw_text.lstrip(_h()).lower().startswith("rememberlist"):
        raw = f"list {raw}".strip()
    sub, _, arg = raw.partition(" ")
    sub, arg = sub.lower(), arg.strip()
    in_private = await _begin(event, "🧠 …")
    try:
        await brain.ensure_ready()
        handler = _MEM.get(sub or "overview")
        if handler is None:
            text = f"Unknown option <code>{esc(sub)}</code>. See <code>{_h()}help mem</code>."
        else:
            text = await handler(event, arg)
    except Exception as e:
        LOGS.exception("mem failed")
        text = f"❌ <code>{esc(str(e)[:300])}</code>"
    if text:
        await _show(event, in_private, text)


async def _mem_overview(event, arg):
    st = await asyncio.to_thread(store.stats)
    caps = store.caps()
    lines = [f"🧠 <b>Second brain</b> · {st['total']} memories · {st['people']} people"]
    if st["categories"]:
        lines.append(" ".join(f"{brain.ICONS.get(c, '📝')}{n}" for c, n in st["categories"]))
    soon = (await brain.upcoming(14))[:6]
    if soon:
        lines += ["", "<b>Coming up</b>"]
        lines += [f"{esc(fmt_day(d))} · {_item_line(r, with_from=False)}" for d, r in soon]
    lines += ["", f"⏰ {st['reminders']} reminders waiting · auto-save {'on' if _auto_on() else 'off'}"]
    if st["pending"]:
        lines.append(f"⏳ {st['pending']} waiting for AI / indexing (retried every {BACKFILL_MINUTES} min)")
    search = ["keywords"] + (["meaning"] if caps["vector"] else []) + (["fuzzy names"] if caps["trgm"] else [])
    lines.append(f"🔎 search: {', '.join(search)}")
    lines.append(_ai_line())
    lines.append(f"\n<i>{_h()}help mem for all options</i>")
    return "\n".join(lines)


def _ai_line() -> str:
    chat = ", ".join(f"{n.split(':')[0]}:{m.split('/')[-1]} ({s})" for n, m, s, _e in brain.brain_router().status()) or "no AI keys set"
    emb = ", ".join(f"{n} ({s})" for n, s, _e in embedding_status()) or "none"
    return f"🤖 AI: {esc(chat)}\n🧭 embeddings: {esc(emb)}"


async def _mem_list(event, arg):
    words = arg.split()
    page = 1
    if words and words[-1].isdigit():
        page = max(1, int(words.pop()))
    category = sender_ids = names = None
    label = ""
    if words:
        token = " ".join(words)
        if token.lower() in brain.CATEGORIES:
            category, label = token.lower(), token.lower()
        else:
            people = await asyncio.to_thread(store.list_people)
            hits = brain.match_people(token, people)
            sender_ids = [p["tg_id"] for p in hits if p.get("tg_id")]
            names = [n.lower() for p in hits for n in [p["name"], *(p.get("aliases") or [])]] or [token.lower()]
            label = token
    rows, total = await asyncio.to_thread(store.list_items, category, sender_ids, names, 15, (page - 1) * 15)
    if not rows:
        return f"Nothing saved{f' for {esc(label)}' if label else ''} yet."
    pages = (total + 14) // 15
    lines = [f"🧠 <b>Memories</b>{f' · {esc(label)}' if label else ''} · {total} (page {page}/{pages})", ""]
    lines += [_item_line(r) for r in rows]
    if page < pages:
        lines.append(f"\n<i>{_h()}mem list {esc(label + ' ' if label else '')}{page + 1} for more</i>")
    return "\n".join(lines)


async def _mem_show(event, arg):
    item_id = _parse_id(arg)
    row = await asyncio.to_thread(store.get_item, item_id) if item_id else None
    if not row:
        return f"No memory <code>{esc(arg or '?')}</code>."
    icon = brain.ICONS.get(row["category"], "📝")
    lines = [f"{icon} <b>{esc(row.get('title'))}</b> <code>#{row['id']}</code> · {esc(row['category'])}", ""]
    if row.get("summary"):
        lines += [esc(row["summary"]), ""]
    who = esc(row["sender_name"]) if row.get("sender_name") else "you"
    lines.append(f"👤 {who} · 🕒 {esc(fmt_when(row.get('msg_date') or row['created_at'], True))}")
    if row.get("chat_title"):
        lines.append(f"💬 {esc(row['chat_title'])}")
    if row.get("link"):
        lines.append(f'🔗 <a href="{esc(row["link"])}">open original message</a>')
    if row.get("due_at"):
        lines.append(f"📅 {esc(row.get('due_kind') or 'date')}: {esc(brain.describe_due(row))}")
    rems = await asyncio.to_thread(store.item_reminders, row["id"])
    live = [r for r in rems if r["status"] in ("planned", "scheduled")]
    if live:
        lines.append("⏰ " + " · ".join(esc(fmt_when(r["fire_at"], True)) for r in live))
    if row.get("tags"):
        lines.append("🏷 " + esc(", ".join(row["tags"])))
    if row.get("people"):
        lines.append("👥 " + esc(", ".join(row["people"])))
    if row.get("note"):
        lines += ["", f"📝 <b>Your note:</b> {esc(row['note'][:600])}"]
    if row.get("raw_text"):
        lines += ["", f"<b>Original:</b>\n<blockquote>{esc(row['raw_text'][:1500])}</blockquote>"]
    state = "private" if row.get("private") else row.get("enrich", "")
    lines.append(f"\n<i>{esc(state)} · {'indexed' if row.get('embedded') else 'no meaning index'} · saved {esc(brain.item_day(row))}</i>")
    return "\n".join(lines)


async def _mem_del(event, arg):
    item_id = _parse_id(arg)
    if not item_id:
        return f"Usage: <code>{_h()}mem del &lt;id&gt;</code>"
    row = await brain.delete_memory(item_id, event.client)
    if not row:
        return f"No memory <code>#{item_id}</code>."
    if row.get("persona_topic"):
        ai_state.delete_owner_note(row["persona_topic"])
    return f"🗑 Deleted <code>#{item_id}</code> {esc(row.get('title') or '')} and its reminders."


async def _mem_due(event, arg):
    days = int(arg) if arg.isdigit() else 30
    rows = await brain.upcoming(min(days, 366))
    if not rows:
        return f"Nothing due in the next {days} days."
    lines = [f"📅 <b>Coming up</b> · next {days} days", ""]
    for d, r in rows[:40]:
        lines.append(f"<b>{esc(fmt_day(d))}</b> · {_item_line(r)}")
    return "\n".join(lines)


async def _mem_remind(event, arg):
    first, _, when_text = arg.partition(" ")
    item_id = _parse_id(first)
    if not item_id or not when_text.strip():
        return f"Usage: <code>{_h()}mem remind &lt;id&gt; &lt;when&gt;</code> e.g. <code>remind 12 tomorrow 9am</code>"
    row = await asyncio.to_thread(store.get_item, item_id)
    if not row:
        return f"No memory <code>#{item_id}</code>."
    at, _rest = split_when(when_text)
    if at is None:
        found = find_when(when_text)
        at = found.at if found and found.has_time else (found.at.replace(hour=9) if found else None)
    if at is None:
        return "Couldn't read that time. Try <code>30m</code>, <code>18:30</code>, <code>tomorrow 9am</code>, <code>friday 8am</code>."
    if not await brain.add_custom_reminder(item_id, at, event.client):
        return "Pick a time in the future."
    return f"⏰ I'll remind you about <code>#{item_id}</code> {esc(row.get('title') or '')} on <b>{esc(fmt_when(at, True))}</b>."


async def _mem_people(event, arg):
    people = await asyncio.to_thread(store.list_people)
    if not people:
        return "No people yet. They're learned from what you save."
    lines = ["👥 <b>People</b>", ""]
    for p in people[:50]:
        rel = f" — <i>{esc(p['relation'])}</i>" if p.get("relation") else ""
        aka = f" (aka {esc(', '.join(p['aliases'][:3]))})" if p.get("aliases") else ""
        lines.append(f"• {esc(p['name'])}{aka}{rel}")
    lines.append(f"\n<i>{_h()}mem rel &lt;name&gt; &lt;relation&gt; to teach one · {_h()}mem forget &lt;name&gt;</i>")
    return "\n".join(lines)


async def _mem_rel(event, arg):
    reply = await event.get_reply_message()
    if reply and arg and not reply.out:
        uid, name = await _sender_of(reply)
        relation = arg
    else:
        parts = arg.rsplit(None, 1)
        if len(parts) < 2:
            return f"Usage: <code>{_h()}mem rel Biruk boss</code> (or reply to their message: <code>rel boss</code>)"
        name, relation = parts[0].strip(" =:"), parts[1]
        uid = None
    relation = relation.strip().lower()[:30]
    if relation in ("-", "none", "remove"):
        relation = None
    person = await asyncio.to_thread(store.upsert_person, name, uid)
    await asyncio.to_thread(store.set_relation, person["id"], relation)
    return f"✨ {esc(person['name'])} = <b>{esc(relation or 'no relation')}</b>. Questions like \"my {esc(relation or '…')}\" now find them."


async def _mem_forget(event, arg):
    name = arg.strip(" =:")
    if not name:
        return f"Usage: <code>{_h()}mem forget Biruk</code>"
    gone = await asyncio.to_thread(store.delete_person, name)
    if not gone:
        return f"No one called {esc(name)}. See <code>{_h()}mem people</code>."
    return (f"🗑 Forgot <b>{esc(gone)}</b>. Memories that mention them stay "
            f"(<code>{_h()}mem list {esc(gone)}</code>, <code>{_h()}mem del &lt;id&gt;</code>).")


async def _mem_auto(event, arg):
    global _auto
    if arg.lower() in _ON + _OFF:
        _auto = arg.lower() in _ON
        kv_set("BRAIN_AUTO", "on" if _auto else "off")
    state = "on" if _auto_on() else "off"
    return (f"Auto-save is <b>{state}</b>. When on, anything you forward to Saved Messages is remembered, and so is "
            f"anything you write there with <code>#kb</code>. <code>{_h()}mem auto on|off</code>")


async def _mem_ai(event, arg):
    router = brain.brain_router()
    if arg:
        names = split_order(arg)
        if names == ["default"]:
            router.set_order(None)
            kv_set_json("BRAIN_AI_ORDER", [])
        else:
            bad = [n for n in names if provider_of(n) not in KNOWN]
            if bad:
                return f"Unknown provider {esc(', '.join(bad))}. Choose from {', '.join(KNOWN)}."
            router.set_order(names)
            kv_set_json("BRAIN_AI_ORDER", names)
    lines = ["🤖 <b>AI order</b> (first that answers wins; failing ones are skipped for a while)", ""]
    for i, (name, model, state, err) in enumerate(router.status(), 1):
        lines.append(f"{i}. <b>{esc(name)}</b> · <code>{esc(model)}</code> · {esc(state)}")
        if err and state != "ok":
            lines.append(f"   <i>{esc(err[:120])}</i>")
    lines.append("")
    lines.append("🧭 embeddings: " + (", ".join(f"{n} ({s})" for n, s, _e in embedding_status()) or "none"))
    lines.append(f"\n<i>{_h()}mem ai groq,nvidia,openrouter (or provider:model) to reorder · {_h()}mem ai default</i>")
    return "\n".join(lines)


async def _mem_reindex(event, arg):
    total_e = total_v = 0
    for _ in range(8):
        e, v = await brain.backfill(event.client, limit=10)
        total_e, total_v = total_e + e, total_v + v
        if not e and not v:
            break
    st = await asyncio.to_thread(store.stats)
    return f"♻️ Enriched {total_e}, indexed {total_v}. Still pending: {st['pending']}."


async def _mem_export(event, arg):
    blob = await brain.export_json()
    bio = io.BytesIO(blob)
    bio.name = f"memories-{datetime.now(ADDIS_TZ):%Y-%m-%d}.json"
    await event.client.send_file("me", bio, caption="🧠 Your memories (JSON backup).")
    return "📦 Exported to Saved Messages."


async def _mem_import(event, arg):
    notes = await asyncio.to_thread(notes_sql.list_notes, 100)
    n = await brain.import_legacy_notes(notes)
    kv_set("BRAIN_LEGACY_IMPORTED", "1")
    return f"📥 Imported {n} old note{'s' if n != 1 else ''}. The AI fills them in within {BACKFILL_MINUTES} min."


_MEM = {
    "overview": _mem_overview, "stats": _mem_overview, "list": _mem_list, "ls": _mem_list, "show": _mem_show,
    "del": _mem_del, "delete": _mem_del, "rm": _mem_del, "due": _mem_due, "agenda": _mem_due,
    "remind": _mem_remind, "people": _mem_people, "rel": _mem_rel, "forget": _mem_forget, "auto": _mem_auto, "ai": _mem_ai,
    "reindex": _mem_reindex, "export": _mem_export, "import": _mem_import,
}


# ───────────────────────────── auto-save ─────────────────────────────


@catub.on(events.NewMessage(outgoing=True))
async def _auto_save(event):
    if event.chat_id != catub.uid or not _auto_on():
        return
    msg = event.message
    text = msg.message or ""
    if text.startswith(_h()) or text.startswith(brain.MARK) or text.startswith("🧠"):
        return
    tagged = re.search(r"(?<!\w)#(kb|remember)\b", text, re.I)
    if not (msg.fwd_from or tagged):
        return
    try:
        async with _slots():
            cap = await capture_message(event, msg, "", False, "auto")
            if tagged and not msg.fwd_from:
                cap.text = re.sub(r"(?<!\w)#(kb|remember)\b", "", cap.text, flags=re.I).strip()
            res = await brain.save_memory(cap, event.client)
        icon = brain.ICONS.get(res.item.get("category"), "📝")
        due = f" · 📅 {brain.describe_due(res.item)}" if res.item.get("due_at") else ""
        note = await msg.reply(f"🧠 #{res.item_id} {icon} {res.item.get('title')}{due}")
        await asyncio.sleep(12)
        await note.delete()
    except Exception as e:
        LOGS.warning(f"auto-save failed: {e}")


# ───────────────────────────── background jobs ─────────────────────────────


async def _backfill_job():
    try:
        await brain.backfill(catub, limit=8)
    except Exception as e:
        LOGS.warning(f"brain backfill: {e}")


async def _planner_job():
    try:
        await brain.run_planner(catub)
    except Exception as e:
        LOGS.warning(f"brain planner: {e}")


async def _startup_job():
    try:
        await brain.ensure_ready()
        order = kv_get_json("BRAIN_AI_ORDER", []) or []
        if order:
            brain.brain_router().set_order(order)
        if not kv_get("BRAIN_LEGACY_IMPORTED"):
            notes = await asyncio.to_thread(notes_sql.list_notes, 100)
            n = await brain.import_legacy_notes(notes)
            kv_set("BRAIN_LEGACY_IMPORTED", "1")
            if n:
                LOGS.info(f"brain: imported {n} old owner notes")
        await brain.run_planner(catub)
    except Exception as e:
        LOGS.warning(f"brain startup: {e}")


def _ensure_scheduler():
    global _sched
    if _sched is None:
        _sched = AsyncIOScheduler(timezone=ADDIS_TZ)
        now = datetime.now(ADDIS_TZ)
        _sched.add_job(_startup_job, "date", run_date=now + timedelta(seconds=90), id="brain_startup")
        _sched.add_job(_backfill_job, "interval", minutes=BACKFILL_MINUTES, id="brain_backfill",
                       next_run_time=now + timedelta(minutes=4), coalesce=True, max_instances=1)
        _sched.add_job(_planner_job, "interval", hours=PLANNER_HOURS, id="brain_planner",
                       next_run_time=now + timedelta(hours=PLANNER_HOURS), coalesce=True, max_instances=1)
    if not _sched.running:
        _sched.start()


try:
    _ensure_scheduler()
except Exception as e:
    LOGS.error(f"brain scheduler init failed: {e}")
