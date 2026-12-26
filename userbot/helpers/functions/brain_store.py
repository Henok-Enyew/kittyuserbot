# Postgres storage for the knowledge base (.remember / .recall / .mem).
#
# Tables (prefix BRAIN_TABLE_PREFIX, default "brain_"):
#   brain_items      one row per memory: original text, AI summary/category/tags/people,
#                    due date, a search document, its full-text vector (tsv, generated)
#                    and its embedding (pgvector, 1024-d)
#   brain_reminders  reminder times per memory and the Telegram scheduled message
#                    that delivers each one
#   brain_people     people the knowledge base knows, with relations ("Biruk" = boss)
#
# Search is three cheap Postgres queries, each capped at a few dozen rows, so cost
# stays flat as the table grows: vector (HNSW, cosine), full text (GIN, 'simple'
# config so Amharic works) and trigram fuzzy match for names and typos (pg_trgm).
# If pgvector or pg_trgm is missing, those searches are skipped (caps()).
#
# Everything here is synchronous SQLAlchemy 1.3; call it through asyncio.to_thread.
# The engine uses pool_pre_ping because the Supabase pooler drops idle connections.

import re
import threading

from sqlalchemy import create_engine, text

from ...ai_assistant.embeddings import EMBED_DIM, EMBED_MODEL
from ...ai_assistant.router import cfg

PREFIX = re.sub(r"[^a-z0-9_]", "", (cfg("BRAIN_TABLE_PREFIX") or "brain_").lower()) or "brain_"
ITEMS, REMINDERS, PEOPLE = f"{PREFIX}items", f"{PREFIX}reminders", f"{PREFIX}people"

ITEM_FIELDS = (
    "source", "chat_id", "chat_title", "msg_id", "msg_date", "link", "sender_id", "sender_name", "media",
    "raw_text", "note", "title", "summary", "category", "tags", "people", "due_at", "due_kind",
    "due_has_time", "recur", "recur_md", "private", "enrich", "enrich_tries", "search_doc", "persona_topic",
)
# Columns returned to callers (never the embedding or tsv)
_COLS = "id, created_at, updated_at, " + ", ".join(ITEM_FIELDS) + ", (embed_model IS NOT NULL) AS embedded"

MAX_ENRICH_TRIES = 10  # AI attempts per memory saved while the AI was down (one per backfill run)

_engine = None
_caps = None
_schema_lock = threading.Lock()

STOPWORDS = set(
    """a an the and or but if of to in on at by for from with about into over after before is are was were be been
    am do does did done have has had i me my mine you your we our they them their he him his she her it its this that
    these those what which who whom whose when where why how all any some can could should would will shall may might
    must not no yes so than then there here just also very really please tell told say said ask asked remind remember
    recall know find show give get got want need did anything something thing things""".split()
)


def engine():
    """Shared engine for the knowledge base (created on first use)."""
    global _engine
    if _engine is None:
        url = cfg("DB_URI") or cfg("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is not set")
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://") :]
        _engine = create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=3, pool_recycle=1800)
    return _engine


def caps() -> dict:
    """{'vector': bool, 'trgm': bool} — which search features this database has."""
    return dict(_caps or {"vector": False, "trgm": False})


def _ensure_extension(conn, name: str) -> bool:
    for sql in (f"CREATE EXTENSION IF NOT EXISTS {name} WITH SCHEMA extensions", f"CREATE EXTENSION IF NOT EXISTS {name}"):
        try:
            with conn.begin():
                conn.execute(text(sql))
            break
        except Exception:
            continue
    return bool(conn.execute(text("SELECT 1 FROM pg_extension WHERE extname = :e"), {"e": name}).scalar())


def ensure_schema(force: bool = False) -> dict:
    """Create extensions, tables and indexes if missing. Safe to call any number of times."""
    global _caps
    with _schema_lock:
        if _caps is not None and not force:
            return caps()
        with engine().connect() as conn:
            found = {"vector": _ensure_extension(conn, "vector"), "trgm": _ensure_extension(conn, "pg_trgm")}
            with conn.begin():
                conn.execute(text(f"""
                    CREATE TABLE IF NOT EXISTS {ITEMS} (
                        id BIGSERIAL PRIMARY KEY,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        source TEXT NOT NULL DEFAULT 'text',
                        chat_id BIGINT, chat_title TEXT, msg_id BIGINT, msg_date TIMESTAMPTZ, link TEXT,
                        sender_id BIGINT, sender_name TEXT, media TEXT,
                        raw_text TEXT NOT NULL DEFAULT '', note TEXT,
                        title TEXT, summary TEXT,
                        category TEXT NOT NULL DEFAULT 'note',
                        tags TEXT[] NOT NULL DEFAULT '{{}}',
                        people TEXT[] NOT NULL DEFAULT '{{}}',
                        due_at TIMESTAMPTZ, due_kind TEXT, due_has_time BOOLEAN NOT NULL DEFAULT false,
                        recur TEXT, recur_md INT[],
                        private BOOLEAN NOT NULL DEFAULT false,
                        enrich TEXT NOT NULL DEFAULT 'pending',
                        enrich_tries INT NOT NULL DEFAULT 0,
                        search_doc TEXT NOT NULL DEFAULT '',
                        tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', coalesce(search_doc, ''))) STORED,
                        embed_model TEXT,
                        persona_topic TEXT
                    )"""))
                conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {PREFIX}items_source ON {ITEMS} (chat_id, msg_id) WHERE msg_id IS NOT NULL"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}items_tsv ON {ITEMS} USING gin (tsv)"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}items_due ON {ITEMS} (due_at) WHERE due_at IS NOT NULL"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}items_sender ON {ITEMS} (sender_id)"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}items_created ON {ITEMS} (created_at DESC)"))
                conn.execute(text(f"""
                    CREATE TABLE IF NOT EXISTS {REMINDERS} (
                        id BIGSERIAL PRIMARY KEY,
                        item_id BIGINT NOT NULL REFERENCES {ITEMS}(id) ON DELETE CASCADE,
                        fire_at TIMESTAMPTZ NOT NULL,
                        label TEXT NOT NULL DEFAULT '',
                        occurrence DATE,
                        sched_msg_id BIGINT,
                        status TEXT NOT NULL DEFAULT 'planned'
                    )"""))
                conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {PREFIX}rem_unique ON {REMINDERS} (item_id, fire_at)"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}rem_status ON {REMINDERS} (status, fire_at)"))
                conn.execute(text(f"""
                    CREATE TABLE IF NOT EXISTS {PEOPLE} (
                        id BIGSERIAL PRIMARY KEY,
                        tg_id BIGINT UNIQUE,
                        name TEXT NOT NULL,
                        relation TEXT,
                        aliases TEXT[] NOT NULL DEFAULT '{{}}',
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )"""))
            if found["vector"]:
                with conn.begin():
                    conn.execute(text(f"ALTER TABLE {ITEMS} ADD COLUMN IF NOT EXISTS embed vector({EMBED_DIM})"))
                    conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}items_embed ON {ITEMS} USING hnsw (embed vector_cosine_ops)"))
            if found["trgm"]:
                try:
                    with conn.begin():
                        conn.execute(text(f"CREATE INDEX IF NOT EXISTS {PREFIX}items_trgm ON {ITEMS} USING gin (search_doc gin_trgm_ops)"))
                except Exception:
                    found["trgm"] = False
        _caps = found
        return caps()


def drop_schema():
    """Remove the knowledge-base tables (used by tests with a throwaway prefix)."""
    global _caps
    with engine().begin() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS {REMINDERS}, {PEOPLE}, {ITEMS} CASCADE"))
    _caps = None


def _vec(vector) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


def _row(r) -> dict:
    return dict(r) if r is not None else None


# ───────────────────────────── items ─────────────────────────────


def insert_item(fields: dict, vector=None) -> int:
    """Insert a memory and return its id."""
    cols = [k for k in ITEM_FIELDS if k in fields]
    params = {k: fields[k] for k in cols}
    col_sql, val_sql = list(cols), [f":{k}" for k in cols]
    if vector is not None and caps()["vector"]:
        col_sql += ["embed", "embed_model"]
        val_sql += ["CAST(:embed AS vector)", ":embed_model"]
        params.update(embed=_vec(vector), embed_model=EMBED_MODEL)
    sql = f"INSERT INTO {ITEMS} ({', '.join(col_sql)}) VALUES ({', '.join(val_sql)}) RETURNING id"
    with engine().begin() as conn:
        return int(conn.execute(text(sql), params).scalar())


def update_item(item_id: int, fields: dict, vector=None):
    """Change some fields (and optionally the embedding) of a memory."""
    cols = [k for k in ITEM_FIELDS if k in fields]
    sets = [f"{k} = :{k}" for k in cols] + ["updated_at = now()"]
    params = {k: fields[k] for k in cols}
    params["id"] = item_id
    if vector is not None and caps()["vector"]:
        sets += ["embed = CAST(:embed AS vector)", "embed_model = :embed_model"]
        params.update(embed=_vec(vector), embed_model=EMBED_MODEL)
    with engine().begin() as conn:
        conn.execute(text(f"UPDATE {ITEMS} SET {', '.join(sets)} WHERE id = :id"), params)


def get_item(item_id: int):
    with engine().connect() as conn:
        return _row(conn.execute(text(f"SELECT {_COLS} FROM {ITEMS} WHERE id = :id"), {"id": item_id}).first())


def find_by_source(chat_id, msg_id):
    """The memory saved from this exact message, if any (re-saving updates it)."""
    if chat_id is None or msg_id is None:
        return None
    with engine().connect() as conn:
        return _row(conn.execute(
            text(f"SELECT {_COLS} FROM {ITEMS} WHERE chat_id = :c AND msg_id = :m"), {"c": chat_id, "m": msg_id}
        ).first())


def find_by_persona_topic(topic: str):
    with engine().connect() as conn:
        return _row(conn.execute(
            text(f"SELECT {_COLS} FROM {ITEMS} WHERE lower(persona_topic) = lower(:t) ORDER BY id DESC LIMIT 1"), {"t": topic}
        ).first())


def fetch_items(ids) -> dict:
    """{id: row} for the given ids."""
    ids = [int(i) for i in ids]
    if not ids:
        return {}
    with engine().connect() as conn:
        rows = conn.execute(text(f"SELECT {_COLS} FROM {ITEMS} WHERE id = ANY(:ids)"), {"ids": ids}).fetchall()
    return {r["id"]: dict(r) for r in rows}


def delete_item(item_id: int):
    """Delete a memory. Returns (row, scheduled Telegram message ids to cancel) or (None, [])."""
    with engine().begin() as conn:
        row = conn.execute(text(f"SELECT {_COLS} FROM {ITEMS} WHERE id = :id"), {"id": item_id}).first()
        if row is None:
            return None, []
        sched = [r[0] for r in conn.execute(
            text(f"SELECT sched_msg_id FROM {REMINDERS} WHERE item_id = :id AND status = 'scheduled' AND sched_msg_id IS NOT NULL"),
            {"id": item_id},
        )]
        conn.execute(text(f"DELETE FROM {ITEMS} WHERE id = :id"), {"id": item_id})
    return dict(row), sched


def list_items(category=None, sender_ids=None, names=None, limit=15, offset=0):
    """Newest memories, optionally only one category and/or people. Returns (rows, total)."""
    where, params = _people_filter(sender_ids, names)
    if category:
        where.append("category = :cat")
        params["cat"] = category
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    params.update(limit=limit, offset=offset)
    with engine().connect() as conn:
        total = conn.execute(text(f"SELECT count(*) FROM {ITEMS} {clause}"), params).scalar()
        rows = conn.execute(
            text(f"SELECT {_COLS} FROM {ITEMS} {clause} ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset"),
            params,
        ).fetchall()
    return [dict(r) for r in rows], int(total)


def all_items() -> list:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(f"SELECT {_COLS} FROM {ITEMS} ORDER BY id")).fetchall()]


def stats() -> dict:
    with engine().connect() as conn:
        total = conn.execute(text(f"SELECT count(*) FROM {ITEMS}")).scalar()
        cats = conn.execute(text(f"SELECT category, count(*) FROM {ITEMS} GROUP BY category ORDER BY 2 DESC")).fetchall()
        pending = conn.execute(text(
            f"SELECT count(*) FROM {ITEMS} WHERE NOT private AND (enrich IN ('pending', 'rules') {_needs_embed('OR')})"
        )).scalar()
        reminders = conn.execute(text(
            f"SELECT count(*) FROM {REMINDERS} WHERE status IN ('planned', 'scheduled') AND fire_at > now()"
        )).scalar()
        people = conn.execute(text(f"SELECT count(*) FROM {PEOPLE}")).scalar()
    return {"total": int(total), "categories": [(c, int(n)) for c, n in cats], "pending": int(pending),
            "reminders": int(reminders), "people": int(people)}


def _needs_embed(joiner: str) -> str:
    """SQL fragment for 'has no embedding yet' (empty when the database has no pgvector)."""
    return f"{joiner} embed_model IS NULL" if caps()["vector"] else ""


def work_queue(limit: int = 10) -> list:
    """Memories that still need AI enrichment or an embedding (newest first)."""
    with engine().connect() as conn:
        rows = conn.execute(text(f"""
            SELECT {_COLS} FROM {ITEMS}
            WHERE NOT private AND ((enrich IN ('pending', 'rules') AND enrich_tries < {MAX_ENRICH_TRIES}) {_needs_embed('OR')})
            ORDER BY enrich_tries, id DESC LIMIT :n"""), {"n": limit}).fetchall()
    return [dict(r) for r in rows]


# ───────────────────────────── search ─────────────────────────────


def _people_filter(sender_ids, names, alias=""):
    where, params = [], {}
    parts = []
    if sender_ids:
        parts.append(f"{alias}sender_id = ANY(:sids)")
        params["sids"] = [int(s) for s in sender_ids]
    if names:
        parts.append(f"{alias}people && CAST(:pnames AS text[])")
        params["pnames"] = [n.lower() for n in names]
    if parts:
        where.append("(" + " OR ".join(parts) + ")")
    return where, params


def _time_filter(since, until, field):
    col = "due_at" if field == "due" else "coalesce(msg_date, created_at)"
    where, params = [], {}
    if since is not None:
        where.append(f"{col} >= :since")
        params["since"] = since
    if until is not None:
        where.append(f"{col} < :until")
        params["until"] = until
    return where, params


def search_vector(qvec, k: int = 30, since=None, until=None, field="created") -> list:
    """[(id, cosine similarity)] nearest memories to the query vector."""
    if qvec is None or not caps()["vector"]:
        return []
    where, params = _time_filter(since, until, field)
    where.append("embed IS NOT NULL")
    params.update(q=_vec(qvec), k=k)
    sql = f"""SELECT id, 1 - (embed <=> CAST(:q AS vector)) AS score FROM {ITEMS}
              WHERE {' AND '.join(where)} ORDER BY embed <=> CAST(:q AS vector) LIMIT :k"""
    with engine().connect() as conn:
        return [(r[0], float(r[1])) for r in conn.execute(text(sql), params)]


def query_terms(*texts, limit: int = 14) -> list:
    """Search words from questions/keywords: lowercase, no stopwords, unique, in order."""
    seen, out = set(), []
    for t in texts:
        for w in re.findall(r"\w+", (t or "").lower()):
            if len(w) < 2 or w in STOPWORDS or w in seen:
                continue
            seen.add(w)
            out.append(w)
    return out[:limit]


def search_text(terms, k: int = 30, since=None, until=None, field="created") -> list:
    """[(id, rank)] full-text matches for ANY of the terms (prefix match for longer words)."""
    terms = [t for t in terms if re.fullmatch(r"\w+", t)]
    if not terms:
        return []
    tsq = " | ".join(f"{t}:*" if len(t) >= 4 else t for t in terms)
    where, params = _time_filter(since, until, field)
    where.append("tsv @@ to_tsquery('simple', :tsq)")
    params.update(tsq=tsq, k=k)
    sql = f"""SELECT id, ts_rank_cd(tsv, to_tsquery('simple', :tsq)) AS r FROM {ITEMS}
              WHERE {' AND '.join(where)} ORDER BY r DESC, id DESC LIMIT :k"""
    with engine().connect() as conn:
        return [(r[0], float(r[1])) for r in conn.execute(text(sql), params)]


def search_fuzzy(phrases, k: int = 15, threshold: float = 0.5) -> list:
    """[(id, similarity)] trigram matches for names and typos ('Biruuk' finds 'Biruk')."""
    phrases = [p.strip().lower() for p in phrases if p and len(p.strip()) >= 3][:6]
    if not phrases or not caps()["trgm"]:
        return []
    sql = f"""SELECT i.id, max(word_similarity(p, lower(i.search_doc))) AS s
              FROM {ITEMS} i, unnest(CAST(:ph AS text[])) AS p
              WHERE word_similarity(p, lower(i.search_doc)) > :t
              GROUP BY i.id ORDER BY s DESC LIMIT :k"""
    with engine().connect() as conn:
        return [(r[0], float(r[1])) for r in conn.execute(text(sql), {"ph": phrases, "t": threshold, "k": k})]


def search_structured(sender_ids=None, names=None, categories=None, since=None, until=None, field="created", k=20):
    """Exact filters (people / categories / time), newest first. Returns ([ids], total matches)."""
    where, params = _people_filter(sender_ids, names)
    if categories:
        where.append("category = ANY(:cats)")
        params["cats"] = list(categories)
    tw, tp = _time_filter(since, until, field)
    where += tw
    params.update(tp)
    if not where:
        return [], 0
    clause = " AND ".join(where)
    order = "due_at ASC NULLS LAST" if field == "due" else "coalesce(msg_date, created_at) DESC"
    params["k"] = k
    with engine().connect() as conn:
        total = conn.execute(text(f"SELECT count(*) FROM {ITEMS} WHERE {clause}"), params).scalar()
        ids = [r[0] for r in conn.execute(text(f"SELECT id FROM {ITEMS} WHERE {clause} ORDER BY {order}, id DESC LIMIT :k"), params)]
    return ids, int(total)


# ───────────────────────────── people ─────────────────────────────


def list_people() -> list:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(f"SELECT * FROM {PEOPLE} ORDER BY updated_at DESC")).fetchall()]


def upsert_person(name: str, tg_id=None, relation=None, alias=None) -> dict:
    """Remember a person (by Telegram id when known, else by name); relation/alias only fill or update."""
    name = (name or "").strip()[:60]
    if not name:
        return None
    with engine().begin() as conn:
        row = None
        if tg_id:
            row = conn.execute(text(f"SELECT * FROM {PEOPLE} WHERE tg_id = :t"), {"t": int(tg_id)}).first()
        if row is None:
            row = conn.execute(
                text(f"SELECT * FROM {PEOPLE} WHERE lower(name) = lower(:n) OR lower(:n) = ANY(SELECT lower(a) FROM unnest(aliases) a) "
                     f"ORDER BY (tg_id IS NULL) LIMIT 1"),
                {"n": name},
            ).first()
        if row is None:
            row = conn.execute(
                text(f"INSERT INTO {PEOPLE} (tg_id, name, relation, aliases) VALUES (:t, :n, :r, CAST(:a AS text[])) RETURNING *"),
                {"t": int(tg_id) if tg_id else None, "n": name, "r": relation, "a": [alias] if alias else []},
            ).first()
            return dict(row)
        aliases = list(row["aliases"] or [])
        if alias and alias.lower() not in (a.lower() for a in aliases) and alias.lower() != row["name"].lower():
            aliases.append(alias)
        if name.lower() != row["name"].lower() and name.lower() not in (a.lower() for a in aliases):
            aliases.append(name)
        row = conn.execute(
            text(f"UPDATE {PEOPLE} SET tg_id = coalesce(tg_id, :t), relation = coalesce(:r, relation), "
                 f"aliases = CAST(:a AS text[]), updated_at = now() WHERE id = :id RETURNING *"),
            {"t": int(tg_id) if tg_id else None, "r": relation, "a": aliases[:10], "id": row["id"]},
        ).first()
        return dict(row)


def delete_person(name: str):
    """Forget a person by name or alias; returns the name removed, or None."""
    with engine().begin() as conn:
        row = conn.execute(text(
            f"DELETE FROM {PEOPLE} WHERE id = (SELECT id FROM {PEOPLE} WHERE lower(name) = lower(:n) "
            f"OR lower(:n) = ANY(SELECT lower(a) FROM unnest(aliases) a) ORDER BY (tg_id IS NULL) DESC LIMIT 1) "
            f"RETURNING name"), {"n": (name or "").strip()}).first()
    return row[0] if row else None


def set_relation(person_id: int, relation):
    with engine().begin() as conn:
        conn.execute(text(f"UPDATE {PEOPLE} SET relation = :r, updated_at = now() WHERE id = :id"),
                     {"r": relation, "id": person_id})


# ───────────────────────────── reminders ─────────────────────────────


def add_reminders(item_id: int, rows) -> int:
    """rows: [(fire_at aware datetime, label, occurrence date or None)].

    A time that already has a live reminder is skipped; a cancelled one is revived.
    """
    n = 0
    with engine().begin() as conn:
        for fire_at, label, occurrence in rows:
            res = conn.execute(
                text(f"INSERT INTO {REMINDERS} (item_id, fire_at, label, occurrence) VALUES (:i, :f, :l, :o) "
                     f"ON CONFLICT (item_id, fire_at) DO UPDATE SET status = 'planned', sched_msg_id = NULL, "
                     f"label = EXCLUDED.label, occurrence = EXCLUDED.occurrence "
                     f"WHERE {REMINDERS}.status IN ('cancelled', 'failed', 'missed')"),
                {"i": item_id, "f": fire_at, "l": label, "o": occurrence},
            )
            n += res.rowcount or 0
    return n


def reminders_to_schedule(until) -> list:
    """Planned reminders firing before `until`, joined with their memory."""
    with engine().connect() as conn:
        rows = conn.execute(text(f"""
            SELECT r.id AS rem_id, r.fire_at, r.label, r.occurrence, i.id, i.title, i.summary, i.raw_text,
                   i.sender_name, i.link, i.chat_title, i.due_at, i.due_has_time, i.due_kind, i.category
            FROM {REMINDERS} r JOIN {ITEMS} i ON i.id = r.item_id
            WHERE r.status = 'planned' AND r.fire_at < :until ORDER BY r.fire_at"""), {"until": until}).fetchall()
    return [dict(r) for r in rows]


def reminders_with_status(status: str) -> list:
    with engine().connect() as conn:
        rows = conn.execute(text(f"SELECT id, item_id, fire_at, sched_msg_id FROM {REMINDERS} WHERE status = :s"),
                            {"s": status}).fetchall()
    return [dict(r) for r in rows]


def mark_reminder(rem_id: int, status: str, sched_msg_id=None):
    with engine().begin() as conn:
        conn.execute(text(f"UPDATE {REMINDERS} SET status = :s, sched_msg_id = coalesce(:m, sched_msg_id) WHERE id = :id"),
                     {"s": status, "m": sched_msg_id, "id": rem_id})


def item_reminders(item_id: int) -> list:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(
            text(f"SELECT * FROM {REMINDERS} WHERE item_id = :i ORDER BY fire_at"), {"i": item_id}
        ).fetchall()]


def cancel_item_reminders(item_id: int, only_future: bool = True) -> list:
    """Cancel a memory's pending reminders; returns the Telegram scheduled message ids to delete."""
    cond = "AND fire_at > now()" if only_future else ""
    with engine().begin() as conn:
        rows = conn.execute(text(
            f"UPDATE {REMINDERS} SET status = 'cancelled' WHERE item_id = :i AND status IN ('planned', 'scheduled') {cond} "
            f"RETURNING sched_msg_id"), {"i": item_id}).fetchall()
    return [r[0] for r in rows if r[0]]


def recurring_items_without_future_reminders() -> list:
    """Yearly memories (birthdays...) whose next occurrence has no reminder yet."""
    with engine().connect() as conn:
        rows = conn.execute(text(f"""
            SELECT {_COLS} FROM {ITEMS} i WHERE recur IS NOT NULL AND recur_md IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM {REMINDERS} r WHERE r.item_id = i.id AND r.fire_at > now()
                            AND r.status IN ('planned', 'scheduled'))""")).fetchall()
    return [dict(r) for r in rows]


def due_between(since, until) -> list:
    """One-off memories due in [since, until), soonest first."""
    with engine().connect() as conn:
        rows = conn.execute(text(
            f"SELECT {_COLS} FROM {ITEMS} WHERE recur IS NULL AND due_at >= :s AND due_at < :u ORDER BY due_at"),
            {"s": since, "u": until}).fetchall()
    return [dict(r) for r in rows]


def recurring_items() -> list:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(
            text(f"SELECT {_COLS} FROM {ITEMS} WHERE recur IS NOT NULL AND recur_md IS NOT NULL")
        ).fetchall()]
