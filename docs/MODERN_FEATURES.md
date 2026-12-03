# Modern Telegram features (2024+ API)

Plugins built on newer Telegram features (API layer 186: stories, reactions,
read dates, message effects, expandable quotes, birthdays). None of them need an
AI key or Telegram Premium. Every command also shows up in `.help`.

| Command | What it does | Plugin |
|---|---|---|
| `.seen` (reply to your msg) | Who read it and when (groups up to 100 members); exact read time in PMs | `insight.py` |
| `.whoreact` (reply) | Who reacted with which emoji | `insight.py` |
| `.online [@user]` | Who's online now / active in the last 15 min; a user's last seen | `insight.py` |
| `.peek [n \| @chat] [count]` | Unread inbox, then read a chat **without** sending read receipts | `insight.py` |
| `.stories @user [-p \| list \| n \| a-b]` | Someone's active / profile stories, or one by number (newest = 1), without calling the "mark viewed" API. Their expired unpinned stories aren't available from Telegram | `stories.py` |
| `.mystories [list \| n \| a-b \| all] [-v]` | Your stories incl. the full archive: browse, download by number (newest = 1), viewer list | `stories.py` |
| `.poststory [text] [-c\|-cf] [-tN]` | Post the replied photo/video, or a generated gradient text story | `stories.py` |
| `.autoreact <emoji\|random\|off>` | Auto-react to a person (reply) or a whole chat; `.autoreacts` lists rules | `autoreact.py` |
| `.fx <emoji> <text>` | Send with a full-screen message effect (PMs; free: 👍 👎 ❤️ 🔥 🎉 💩) | `fx.py` |
| `.cq [title \|] <text>` | Expandable collapsed quote; reply to re-post a long message collapsed | `fx.py` |
| `.remind <when> <text>` | Reminder as a scheduled message in Saved Messages, so it survives restarts; `.reminders`, `.unremind` | `remind.py` |
| `.snooze <2h\|tomorrow 8am\|forever\|off>` | Mute a chat until a time (Telegram unmutes it itself) | `chattools.py` |
| `.find <words> [-n 50]` | Search all chats at once, results with tap-able links | `chattools.py` |
| `.export [count] [txt]` | Export the chat to a Telegram-styled HTML (or txt) file in Saved Messages | `chattools.py` |
| `.wrapped [50k\|2026\|30d\|full] [-all]` | Chat Wrapped: two cards (stats, timeline, hours, top words; then awards like fastest replier, ghost, night owl, comedian, best duo, most loved message). Reads up to 1M messages with progress, `stop` ends early. `-all` covers every DM and group and goes to Saved Messages. Reply for one person | `wrapped.py` |
| `.recap [year\|all] [-here] [-fresh]` | Telegram Recap for your whole account: up to 12 story cards (cover with persona and your people's faces, messages per month or year, the hour and weekday you text most, longest streak and busiest day, your people with reply speed and who starts, group life with your share and who tags you, top words and emojis, Amharic share, media mix, reactions and most loved message, shout-outs, your channels' views, little numbers). Reads only your own messages; finished years are saved, so `all` reads a past year once. Cards go to Saved Messages unless `-here` | `recap.py` |
| `.sttxt [-style] <text>` / `.stcr [-style] <text>` | Text stickers in 18 styles (comic, neon, fire, 3D, chrome, candy, gold, pixel, slime, glitch, ice, rainbow, chat bubble, story tag, highlighter, meme, color, gradient). Amharic and English mix freely. Pick by name or number (`-neon`, `-3`), or get a random fancy (`.sttxt`) / clean (`.stcr`) one; `-list` sends a picture of every style. Works on a reply | `stickerfun.py` |
| `.bdays [refresh]` | Upcoming birthdays of your contacts | `birthdays.py` |
| `.bdwish remind\|auto\|off\|send\|msg` | Daily 08:00 birthday check; `auto` wishes people with the 🎉 effect | `birthdays.py` |
| `.quiz [n] [category] [level]` | Native Telegram quiz polls from Open Trivia DB | `quiz.py` |
| `.ethdate [date]` | Today in the Ethiopian calendar (Amharic + English + Ge'ez numerals), Ethiopian time, next holiday | `habesha.py` |
| `.ethconv <date>` | Convert Gregorian ⇄ Ethiopian (`2026-11-24`, `15 hidar 2019`, `ኅዳር 15 2019`) | `habesha.py` |
| `.holidays [n]` | Upcoming Ethiopian public holidays; Fasika computed yearly, Muslim holidays ≈ | `habesha.py` |
| `.birr [amount] [cur]` | ETB exchange rates, keyless (open.er-api.com, daily official rate) | `habesha.py` |
| `.countdown <holiday\|date\|2h> [\| title]` | Live self-updating countdown message, survives restarts; `.countdowns`, `.countdown stop` | `countdown.py` |
| `.kw add\|del\|list\|ignore\|on\|off` | Keyword alerts: Saved Messages ping when your words appear in any group | `kw.py` |
| `.biz on\|hours\|away\|greet\|test` | Free "Telegram Business": away messages outside working hours + greetings | `biz.py` |
| `.vfx <effect>` (reply) | Voice changer via ffmpeg: chipmunk, deep, robot, alien, echo, radio, 8d, reverse… | `voicefx.py` |
| `.antidelete on\|off` | Logs deleted / edited private messages to Saved Messages (opt-in, in-memory) | `antidelete.py` |
| `.raffle [n]` | Giveaway: animated draw among people who reacted/replied (or recent members) | `groupfun.py` |
| `.top [24h\|7d\|30d]` | Leaderboard of who talks the most | `groupfun.py` |
| `.declutter [archive\|read]` | Find never-read channels, dead groups, deleted accounts, old bots; archive or mark read | `declutter.py` |
| `.capsule <when> <text>` | Time-capsule message delivered to this chat up to a year later | `remind.py` |
| `.kitty [on\|off\|pet\|treat\|name\|coat\|public\|notify\|stats\|reset]` | Pixel cat that follows your life: eats LeetCode problems, sulks when the streak breaks, sleeps on your keyboard at 2-5 AM, grows kitten → legend | `kitty.py` |
| `.livepfp [on\|off\|scene\|preview\|now\|every\|shuffle]` | Living profile photo: pixel city with a lit window per problem solved today, streak beacon, real Addis sky/moon/weather, sleeps when you're offline, Kitty on the roof | `livepfp.py` |
| `.remember [-p] [-ai] [note]` (or `.save`, `.note`) | Second brain: reply to any message and/or write text. The AI titles, summarizes, tags and files it (who said it, which chat), learns people ("my boss" = Biruk), and turns dates into reminders. Works without AI too | `remember.py` |
| `.recall <question>` | Ask your memories in plain words, English or Amharic ("what did my boss ask me?", "የእፁብ ልደት መቼ ነው?"). Answers cite `#ids` with links to the original message | `remember.py` |
| `.mem [list\|show\|del\|due\|remind\|people\|rel\|forget\|auto\|ai\|reindex\|export\|import]` | Browse and manage memories, people, reminders, the AI order and auto-save | `remember.py` |

Times are parsed and shown in Africa/Addis_Ababa time (`10m`, `1h30m`, `18:30`,
`6pm`, `tomorrow 9am`).

Shared helpers live in `userbot/helpers/functions/`: `kittytime.py` (time
parsing), `ethiocal.py` (Ethiopian calendar, Ge'ez numerals, holidays), `kittychat.py` (names, links, message labels), `kittycard.py` and
`wrapped_card.py` (streaming stats + Pillow rendering), `recap_stats.py` (mergeable per-year counters for `.recap`, cached as JSON) and `recap_cards.py` (the story cards, Archivo font in `helpers/fonts`, SIL OFL), `stickertext.py` (the 18 sticker styles), `fontmix.py` (mixed English/Amharic text in images: letters a style font lacks are drawn with the bundled Noto Sans Ethiopic in `helpers/fonts`, SIL OFL), `kittylife.py` (live signals: online status,
Open-Meteo weather, LeetCode solves and streak), `kittypet.py` (Kitty's simulation,
no Telegram code), `pixelscene.py` (80x80 pixel-art city, sprites, status card) and
`kittystore.py` (glue between them), and the knowledge base: `brain_dates.py` (date
phrases → dates, no AI), `brain_store.py` (Supabase tables and searches) and `brain_core.py`
(save, recall, reminders).

## Knowledge base (`.remember` / `.recall` / `.mem`)

How a save works (`brain_core.save_memory`):
1. The command keeps both the replied message and your note (`.remember` replying to your
   boss + "I need to do this on november 30"). Voice notes are transcribed with Groq Whisper.
2. An AI reads it and returns title, summary, category (13 fixed ones), tags, people, and the
   date *phrase*. Dates are computed by `brain_dates.py`, never by the AI. A date in your note
   wins, and relative words ("tomorrow", "ነገ") count from when the message was sent.
3. The text is embedded (NVIDIA `nemotron-3.5-embed-1b`, 1024-d; the same model on OpenRouter
   is the fallback) and stored in Supabase with a full-text index and a trigram index.
4. Deadlines, events and birthdays get reminders: Telegram scheduled messages in Saved
   Messages, so `.reminders` / `.unremind` see them too. Yearly ones (Ethiopian or
   Gregorian) are re-planned every 6 hours, 40 days ahead. "Remind me at 10 to ..." fires at 10. A reminder row set to
   `retire` in the database has its Telegram copy deleted at the next planner run.

How a question works (`brain_core.recall`): a small AI call (or rules) turns the question
into keywords, people, categories and a time range. Four searches run in parallel (meaning,
keywords, fuzzy names, filters, 15-30 rows each), get fused with reciprocal rank fusion, and
only the best 12 (within ~6500 characters) go to the AI that writes the answer. The data can
grow without the prompt growing.

Failover: the knowledge base has its own AI order, default
`groq:qwen/qwen3.8-27b, groq:openai/gpt-oss-120b, nvidia, openrouter, mistral` (Qwen and
GPT-OSS read Amharic correctly; NVIDIA's Nemotron does not). A failing provider is benched
(bad key 6 h, rate limit 2 min, other errors 1-30 min) and the next one answers. If every AI
is down, saving uses rules and recall shows the best search matches. A job enriches the
rules-only saves every 15 min once an AI is back. `-p` saves a memory that no AI ever sees
(keyword search only).

Settings: `BRAIN_AI_ORDER` (env or `.mem ai ...`, entries are `provider` or `provider:model`),
`BRAIN_<PROVIDER>_MODEL`, `BRAIN_TABLE_PREFIX` (default `brain_`). Tables: `brain_items`,
`brain_reminders`, `brain_people` (pgvector and pg_trgm are used when available; the bot
creates them). The router (`ai_assistant/router.py`) and embeddings
(`ai_assistant/embeddings.py`) can be reused by other features.

Settings are stored in the `globals` table: `AUTOREACT_RULES`, `BDWISH_MODE`,
`BDWISH_MSG`, `BDWISH_SENT`, `BDWISH_LAST`, `BDAY_CACHE`, `COUNTDOWNS`,
`KW_STATE`, `BIZ_STATE`, `ANTIDELETE`. Kitty, the living photo and the knowledge base keep
their state in `kitty_kv` (`KITTY_PET`, `LIVEPFP`, `BRAIN_AUTO`, `BRAIN_AI_ORDER`,
`BRAIN_LEGACY_IMPORTED`). Both are off until you turn them on.
