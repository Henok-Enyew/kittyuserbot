# Failover router over the chat providers in providers/.
#
#   reply = await get_router().complete(messages)            # first provider that answers
#   data, reply = await get_router().complete_json(messages)  # same, but the reply must be a JSON object
#   get_router("brain", order_env="BRAIN_AI_ORDER", default_order=[...])  # a feature's own order
#
# Order entries are "provider" or "provider:model" (e.g. "groq:qwen/qwen3.8-27b"),
# so one key can appear twice with different models (Groq rate-limits per model).
# The default router uses AI_ROUTER_ORDER, else AI_PROVIDER first, then nvidia, groq,
# openrouter, mistral; entries without an API key are skipped. Each call has a hard
# timeout, and an entry that fails is benched for a while (circuit breaker) so the
# next request goes straight to one that works:
#   bad key / billing (401, 402, 403)  -> 6 h
#   rate limit (429)                   -> 2 min
#   anything else                      -> 1, 2, 4 ... 30 min (doubles per failure in a row)
# If every provider is benched, all are tried anyway: a slow answer beats none.

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field

from .providers import get_ai_provider

KNOWN = ("nvidia", "groq", "openrouter", "mistral")
KEY_ENV = {
    "nvidia": "NVIDIA_API_KEY",
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}
MODEL_ENV = {
    "nvidia": ("NVIDIA_MODEL", "AI_MODEL"),
    "groq": ("GROQ_MODEL",),
    "openrouter": ("OPENROUTER_MODEL",),
    "mistral": ("MISTRAL_MODEL",),
}
# Used when no *_MODEL is configured. openrouter/free only routes to free models,
# while the provider's own default (openrouter/auto) may pick a paid one.
ROUTER_DEFAULT_MODEL = {"openrouter": "openrouter/free"}

LONG_BENCH = 6 * 3600
RATE_BENCH = 120
BASE_BENCH = 60
MAX_BENCH = 1800


def cfg(key: str, default=None):
    """Setting from the environment, then from Config (works in tests without the bot)."""
    val = os.environ.get(key)
    if val not in (None, ""):
        return val
    try:
        from userbot.Config import Config

        val = getattr(Config, key, None)
    except Exception:
        val = None
    return default if val in (None, "") else val


class AIUnavailable(Exception):
    """Every provider failed. .errors maps provider -> short reason."""

    def __init__(self, errors: dict):
        self.errors = errors
        detail = "; ".join(f"{k}: {v}" for k, v in errors.items()) or "no provider has an API key"
        super().__init__(f"all AI providers failed ({detail})")


@dataclass
class ProviderHealth:
    """Circuit-breaker state for one provider (shared by chat and embedding calls)."""

    fails: int = 0
    down_until: float = 0.0
    last_error: str = ""
    last_ok: float = 0.0
    ok_calls: int = 0
    failed_calls: int = 0

    def available(self, now: float = None) -> bool:
        return (now or time.time()) >= self.down_until

    def record_ok(self):
        self.fails = 0
        self.down_until = 0.0
        self.last_ok = time.time()
        self.ok_calls += 1

    def record_fail(self, error: str):
        """Bench the provider for a time that depends on the kind of error."""
        self.fails += 1
        self.failed_calls += 1
        self.last_error = (error or "error")[:200]
        self.down_until = time.time() + bench_seconds(error, self.fails)

    def record_soft_fail(self, error: str):
        """The provider answered but the answer was unusable (bad JSON): note it, no bench."""
        self.failed_calls += 1
        self.last_error = (error or "bad answer")[:200]


def bench_seconds(error: str, fails_in_row: int) -> int:
    """How long to skip a provider after `error` (see the table at the top of this file)."""
    text = (error or "").lower()
    status = re.search(r"\((\d{3})\)|\b(40[123]|429)\b", text)
    code = next((g for g in status.groups() if g), "") if status else ""
    if code in ("401", "402", "403") or any(
        w in text for w in ("subscription", "insufficient", "billing", "unauthorized", "invalid api key")
    ):
        return LONG_BENCH
    if code == "429" or "rate limit" in text or "too many requests" in text:
        return RATE_BENCH
    return min(MAX_BENCH, BASE_BENCH * 2 ** max(0, fails_in_row - 1))


_HEALTH: dict = {}


def health(name: str) -> ProviderHealth:
    """Shared health record for a provider name (e.g. 'nvidia', 'embed:openrouter')."""
    return _HEALTH.setdefault(name, ProviderHealth())


@dataclass
class RouterReply:
    text: str
    provider: str
    value: object = None
    tried: list = field(default_factory=list)


def parse_json_object(text: str) -> dict:
    """First JSON object in a model reply (code fences, prose and trailing commas tolerated)."""
    if not text:
        raise ValueError("empty reply")
    cleaned = re.sub(r"```(?:json)?", "", text, flags=re.I)
    start = cleaned.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    chunk = cleaned[start : i + 1]
                    for candidate in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):
                        try:
                            obj = json.loads(candidate)
                        except ValueError:
                            continue
                        if isinstance(obj, dict):
                            return obj
                    break
        start = cleaned.find("{", start + 1)
    raise ValueError("no JSON object in reply")


class AIRouter:
    """Chat completions with automatic failover across the configured providers."""

    def __init__(self, order=None, timeout: float = 30.0, order_env: str = "AI_ROUTER_ORDER",
                 default_order=None, model_env_prefix: str = ""):
        self._order = list(order) if order else None
        self.timeout = timeout
        self.order_env = order_env
        self.default_order = list(default_order) if default_order else None
        self.model_env_prefix = model_env_prefix
        self._instances = {}

    def order(self) -> list:
        """Entries ("provider" or "provider:model") to try, in order, that have an API key."""
        if self._order:
            entries = self._order
        else:
            entries = split_order(cfg(self.order_env) or "")
            if not entries and self.default_order:
                entries = self.default_order
            if not entries:
                first = (cfg("AI_PROVIDER") or "").strip().lower()
                entries = ([first] if first in KNOWN else []) + list(KNOWN)
        seen, out = set(), []
        for entry in entries:
            provider = provider_of(entry)
            if provider in KNOWN and entry not in seen and cfg(KEY_ENV[provider]):
                seen.add(entry)
                out.append(entry)
        return out

    def set_order(self, entries):
        """Override the order at runtime (None goes back to the configured order)."""
        self._order = [e for e in (entries or []) if provider_of(e) in KNOWN] or None

    def model_for(self, entry: str):
        provider, _, model = entry.partition(":")
        if model:
            return model
        envs = ((f"{self.model_env_prefix}{provider.upper()}_MODEL",) if self.model_env_prefix else ()) + MODEL_ENV.get(provider, ())
        for env in envs:
            val = cfg(env)
            if val:
                return val
        return ROUTER_DEFAULT_MODEL.get(provider)

    def _provider(self, entry: str):
        provider = provider_of(entry)
        key, model = cfg(KEY_ENV[provider]), self.model_for(entry)
        cache_key = (provider, key, model)
        inst = self._instances.get(cache_key)
        if inst is None:
            inst = get_ai_provider(provider, key, model=model)
            self._instances[cache_key] = inst
        return inst

    async def complete(self, messages, *, temperature=0.2, max_tokens=700, timeout=None, accept=None) -> RouterReply:
        """Ask providers in order until one answers.

        accept(text) may return a parsed value or raise ValueError to reject the
        answer (then the next provider is asked). Raises AIUnavailable when all fail.
        """
        names = self.order()
        if not names:
            raise AIUnavailable({})
        now = time.time()
        ready = [n for n in names if health(n).available(now)]
        queue = ready or names
        errors, tried = {}, []
        for name in queue:
            tried.append(name)
            h = health(name)
            try:
                prov = self._provider(name)
                text = await asyncio.wait_for(
                    prov.generate_response(messages, temperature=temperature, max_tokens=max_tokens),
                    timeout or self.timeout,
                )
            except asyncio.TimeoutError:
                h.record_fail("timeout")
                errors[name] = "timeout"
                continue
            except Exception as e:
                h.record_fail(str(e))
                errors[name] = _short(e)
                continue
            text = strip_thinking(text)
            value = None
            if accept is not None:
                try:
                    value = accept(text)
                except ValueError as e:
                    h.record_soft_fail(str(e))
                    errors[name] = f"unusable answer: {e}"
                    continue
            h.record_ok()
            return RouterReply(text=text, provider=name, value=value, tried=tried)
        raise AIUnavailable(errors)

    async def complete_json(self, messages, *, validate=None, **kw):
        """complete() whose answer must contain a JSON object; returns (dict, RouterReply).

        validate(dict) may clean the object up or raise ValueError to try the next provider.
        """

        def accept(text):
            obj = parse_json_object(text)
            return validate(obj) if validate else obj

        reply = await self.complete(messages, accept=accept, **kw)
        return reply.value, reply

    def status(self) -> list:
        """[(entry, model, state, last_error)] for every entry with a key."""
        now = time.time()
        rows = []
        for n in self.order():
            h = health(n)
            if h.available(now):
                state = "ok" if h.ok_calls or not h.failed_calls else "retrying"
            else:
                state = f"benched {int((h.down_until - now) // 60) + 1} min"
            rows.append((n, self.model_for(n) or "default", state, h.last_error))
        return rows


def _short(e: Exception) -> str:
    text = re.sub(r"\s+", " ", str(e)).strip()
    return text[:140] or e.__class__.__name__


def split_order(raw: str) -> list:
    """'groq:qwen/qwen3.8-27b, nvidia' -> ['groq:qwen/qwen3.8-27b', 'nvidia'] (provider part lowercased)."""
    out = []
    for part in re.split(r"[,\s]+", raw or ""):
        provider, sep, model = part.strip().partition(":")
        if provider:
            out.append(f"{provider.lower()}{sep}{model}")
    return out


def provider_of(entry: str) -> str:
    return (entry or "").partition(":")[0].lower()


def strip_thinking(text: str) -> str:
    """Drop <think>...</think> blocks some reasoning models put in the answer."""
    if text and "<think>" in text:
        text = re.sub(r"<think>.*?(</think>|$)", "", text, flags=re.S).strip()
    return text


_ROUTERS = {}


def get_router(name: str = "default", **config) -> AIRouter:
    """Named process-wide routers; config (order_env, default_order, ...) is used on first call."""
    router = _ROUTERS.get(name)
    if router is None:
        router = _ROUTERS[name] = AIRouter(**config)
    return router
