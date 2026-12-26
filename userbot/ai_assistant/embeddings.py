# Text embeddings with failover, for semantic search (the knowledge base in .remember / .recall).
#
#   vectors, backend = await embed_texts(["Biruk asked for the Q3 report"], kind="passage")
#   qvec = await embed_query("what did my boss ask me to do")
#
# One model, two hosts: NVIDIA's nemotron-3.5-embed-1b on build.nvidia.com and the
# same model on OpenRouter (free). Both return identical vectors (checked: cosine
# 1.0), so a memory embedded by one can be searched with a query embedded by the
# other. Switching to a different model would make old vectors incomparable, so
# EMBED_MODEL is stored next to every vector and a model change means re-embedding.
#
# Vectors are 1024-d (the model is Matryoshka-trained, so a 1024 cut keeps most of
# the quality and fits a pgvector HNSW index) and unit length (cosine = dot product).

import asyncio
import math

import aiohttp

from .router import cfg, health

EMBED_MODEL = "nemotron-3.5-embed-1b"
EMBED_DIM = 1024
MAX_CHARS = 6000  # per input; longer text is cut (the summary + tags come first anyway)
BATCH = 16

BACKENDS = (
    # name, url, key setting, model id on that host, sends encoding_format
    ("nvidia", "https://integrate.api.nvidia.com/v1/embeddings", "NVIDIA_API_KEY", "nvidia/nemotron-3.5-embed-1b", True),
    ("openrouter", "https://openrouter.ai/api/v1/embeddings", "OPENROUTER_API_KEY", "nvidia/nemotron-3.5-embed-1b:free", False),
)


class EmbeddingUnavailable(Exception):
    pass


def _normalize(vec):
    norm = math.sqrt(sum(x * x for x in vec))
    if not norm or not math.isfinite(norm):
        raise ValueError("zero or non-finite vector")
    return [x / norm for x in vec]


def parse_embedding_response(data: dict, count: int) -> list:
    """Vectors from an OpenAI-style /embeddings response, checked and unit-normalised."""
    items = (data or {}).get("data")
    if not isinstance(items, list) or len(items) != count:
        raise ValueError(f"expected {count} embeddings, got {len(items) if isinstance(items, list) else 'none'}")
    out = [None] * count
    for pos, item in enumerate(items):
        idx = item.get("index", pos)
        vec = item.get("embedding")
        if not isinstance(vec, list) or len(vec) != EMBED_DIM:
            raise ValueError(f"embedding has {len(vec) if isinstance(vec, list) else 'no'} dims, want {EMBED_DIM}")
        if not 0 <= idx < count or out[idx] is not None:
            raise ValueError("bad embedding index")
        out[idx] = _normalize([float(x) for x in vec])
    return out


async def _post(url: str, key: str, payload: dict, timeout: float) -> dict:
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession() as session:
        async with session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP ({r.status}): {(await r.text())[:200]}")
            return await r.json(content_type=None)


async def _embed_batch(texts: list, kind: str, timeout: float):
    errors = {}
    ready = [b for b in BACKENDS if cfg(b[2]) and health(f"embed:{b[0]}").available()]
    queue = ready or [b for b in BACKENDS if cfg(b[2])]
    for name, url, key_env, model, send_format in queue:
        h = health(f"embed:{name}")
        payload = {"model": model, "input": texts, "input_type": kind, "dimensions": EMBED_DIM}
        if send_format:
            payload["encoding_format"] = "float"
        try:
            data = await asyncio.wait_for(_post(url, cfg(key_env), payload, timeout), timeout + 5)
            vectors = parse_embedding_response(data, len(texts))
        except Exception as e:
            h.record_fail(str(e) if not isinstance(e, asyncio.TimeoutError) else "timeout")
            errors[name] = str(e)[:120] or e.__class__.__name__
            continue
        h.record_ok()
        return vectors, name
    raise EmbeddingUnavailable("; ".join(f"{k}: {v}" for k, v in errors.items()) or "no embedding API key set")


async def embed_texts(texts, kind: str = "passage", timeout: float = 25.0):
    """Embed texts ('passage' for stored memories, 'query' for questions).

    Returns (vectors, backend name). Raises EmbeddingUnavailable when every backend fails.
    """
    texts = [((t or "").strip() or "(empty)")[:MAX_CHARS] for t in texts]
    vectors, used = [], None
    for i in range(0, len(texts), BATCH):
        part, used = await _embed_batch(texts[i : i + BATCH], kind, timeout)
        vectors.extend(part)
    return vectors, used


async def embed_query(text: str):
    """Query vector, or None when no backend is reachable (callers fall back to keyword search)."""
    try:
        vectors, _ = await embed_texts([text], kind="query", timeout=15.0)
        return vectors[0]
    except EmbeddingUnavailable:
        return None


def embedding_status() -> list:
    """[(backend, state, last_error)] for every backend with a key."""
    rows = []
    for name, _url, key_env, _model, _fmt in BACKENDS:
        if not cfg(key_env):
            continue
        h = health(f"embed:{name}")
        state = "ok" if h.available() else "benched"
        rows.append((name, state, h.last_error))
    return rows
