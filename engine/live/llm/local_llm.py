"""LocalLLM — runs pipeline agents on a self-hosted OpenAI-compatible server.

Built for the owner's home DGX Spark cluster (vLLM serving GLM 5.3 Flash), but
works with any OpenAI-compatible endpoint (vLLM, Ollama, LM Studio…). Same
duck-type as GeminiClient / ClaudeClient / OpenRouterLLM:

    .invoke_structured(prompt, schema) -> BaseModel | None
    .invoke_text(prompt) -> str

Configured purely from env (see engine/config.py):
    LOCAL_LLM_BASE_URL   e.g. https://host:8443/v1
    LOCAL_LLM_API_KEY    bearer key for that server
    LOCAL_LLM_MODEL      model id the server lists under /v1/models

Design notes, all learned from testing the real box:
  * It is a REASONING model and reasoning tokens count against max_tokens, so
    a small budget returns an empty answer. We always give a large budget.
  * The server accepts only a few requests at once, so calls are throttled by
    a process-wide semaphore (LOCAL_LLM_MAX_CONCURRENCY).
  * vLLM can constrain output to a JSON schema (`response_format`). We try
    that first because it guarantees parseable output; if the server rejects
    the schema (HTTP 400) we fall back to "JSON in the prompt" + extraction.
  * A home server can be offline. Every failure returns None / "" — callers
    already treat that as "agent produced nothing", never as a crash.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional, Type, TypeVar

import httpx
from pydantic import BaseModel

from ...config import (
    LOCAL_LLM_API_KEY,
    LOCAL_LLM_BASE_URL,
    LOCAL_LLM_MAX_CONCURRENCY,
    LOCAL_LLM_MODEL,
)
from .openrouter import extract_json

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# Prefix used in `model_override` to route a pipeline run to this client.
LOCAL_PREFIX = "local:"

# Generous: reasoning + answer both come out of this budget.
_MAX_TOKENS_STRUCTURED = 24000
_MAX_TOKENS_TEXT = 16000
# One slow, long generation on a busy box can take many minutes.
_TIMEOUT_S = 1500.0

# Thread-level gate so the cap holds across event loops (bake-off jobs and the
# Signal Desk each run their own loop / thread).
_gate = threading.BoundedSemaphore(max(1, LOCAL_LLM_MAX_CONCURRENCY))
_gate_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="local-llm-gate")


async def _acquire_slot(timeout: Optional[float]) -> bool:
    """Wait for a request slot without blocking the event loop.

    Returns False if none freed up within `timeout`. If the awaiting task is
    cancelled, the worker thread may still win the slot afterwards — in that
    case it is handed straight back, so a cancellation can never leak one.
    """
    cf = _gate_pool.submit(_gate.acquire, True, timeout if timeout else None)
    try:
        return bool(await asyncio.wrap_future(cf))
    except asyncio.CancelledError:
        def _give_back(f) -> None:
            try:
                if f.result():
                    _gate.release()
            except Exception:  # noqa: BLE001
                pass
        cf.add_done_callback(_give_back)
        raise


class LocalLLMError(RuntimeError):
    pass


def is_configured() -> bool:
    return bool(LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL)


def is_local_override(model_override: Optional[str]) -> bool:
    return bool(model_override) and str(model_override).startswith(LOCAL_PREFIX)


async def health(timeout: float = 10.0) -> dict[str, Any]:
    """Cheap reachability probe: is the box up and serving the model?"""
    if not is_configured():
        return {"ok": False, "configured": False, "error": "LOCAL_LLM_* not set"}
    url = LOCAL_LLM_BASE_URL.rstrip("/") + "/models"
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(url, headers=_headers())
        if r.status_code != 200:
            return {"ok": False, "configured": True,
                    "error": f"HTTP {r.status_code}"}
        ids = [m.get("id") for m in (r.json().get("data") or [])]
        return {
            "ok": LOCAL_LLM_MODEL in ids, "configured": True,
            "model": LOCAL_LLM_MODEL, "models_served": ids,
            "latency_s": round(time.monotonic() - started, 2),
            "error": None if LOCAL_LLM_MODEL in ids else "model not served",
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "configured": True, "error": str(e)[:200]}


def _headers() -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if LOCAL_LLM_API_KEY:
        h["Authorization"] = f"Bearer {LOCAL_LLM_API_KEY}"
    return h


class LocalLLM:
    """Drop-in LLM client backed by the self-hosted model."""

    def __init__(self, temperature: float = 0.2,
                 usage_sink: Optional[list] = None, *,
                 timeout: float = _TIMEOUT_S, max_retries: int = 3,
                 gate_timeout: Optional[float] = None) -> None:
        """`timeout` / `max_retries` bound one call; `gate_timeout` bounds the
        wait for a free request slot (None = wait as long as it takes).

        The research pipeline keeps the patient defaults. Time-critical callers
        (the Signal Desk) pass short values so one hung call or a busy box
        costs minutes, not an hour.
        """
        if not is_configured():
            raise LocalLLMError(
                "Local LLM is not configured. Set LOCAL_LLM_BASE_URL, "
                "LOCAL_LLM_API_KEY and LOCAL_LLM_MODEL."
            )
        self.model = LOCAL_LLM_MODEL
        self.url = LOCAL_LLM_BASE_URL.rstrip("/") + "/chat/completions"
        self.temperature = temperature
        # optional list[dict] — one {tokens, secs} row per call, for throughput stats
        self.usage_sink = usage_sink
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.gate_timeout = gate_timeout

    # ------------------------------------------------------------------ #
    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        """One throttled call. Returns {text, tokens, secs, status, error}."""
        started = time.monotonic()
        last_err: Optional[str] = None
        status = 0
        for attempt in range(self.max_retries):
            # The slot is held only while a request is actually in flight —
            # never across a back-off sleep.
            if not await _acquire_slot(self.gate_timeout):
                last_err = "model busy: no free request slot"
                break
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    r = await client.post(self.url, headers=_headers(), json=body)
                status = r.status_code
                if status == 200:
                    j = r.json()
                    choice = (j.get("choices") or [{}])[0]
                    text = (choice.get("message") or {}).get("content") or ""
                    usage = j.get("usage") or {}
                    out = {
                        "text": text,
                        "tokens": usage.get("completion_tokens"),
                        "secs": round(time.monotonic() - started, 1),
                        "status": 200,
                        "finish": choice.get("finish_reason"),
                        "error": None,
                    }
                    if self.usage_sink is not None:
                        self.usage_sink.append(
                            {"tokens": out["tokens"] or 0, "secs": out["secs"]})
                    if not text and choice.get("finish_reason") == "length":
                        out["error"] = "token budget spent on reasoning"
                    return out
                last_err = f"HTTP {status}: {r.text[:200]}"
                if status not in (408, 429, 500, 502, 503, 504):
                    break
            except Exception as e:  # noqa: BLE001 — offline box, timeout, DNS…
                last_err = f"{type(e).__name__}: {str(e)[:160]}"
            finally:
                _gate.release()
            if attempt < self.max_retries - 1:
                await asyncio.sleep(min(30.0, 5.0 * (2 ** attempt)))
        return {"text": "", "tokens": None,
                "secs": round(time.monotonic() - started, 1),
                "status": status, "finish": None,
                "error": last_err or "unknown error"}

    def _body(self, prompt: str, system: Optional[str], max_tokens: int) -> dict[str, Any]:
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return {"model": self.model, "messages": messages,
                "temperature": self.temperature, "max_tokens": max_tokens}

    # ------------------------------------------------------------------ #
    async def invoke_structured(self, prompt: str, schema: Type[T]) -> T | None:
        schema_dict = schema.model_json_schema()
        system = ("You are a precise financial analyst. Return ONLY a single JSON "
                  "object that matches the given schema — no prose, no markdown fences.")
        full = (f"{prompt}\n\nReturn ONLY valid JSON matching this schema:\n"
                f"{json.dumps(schema_dict)}")

        # 1) Schema-constrained decoding (guarantees parseable output).
        body = self._body(full, system, _MAX_TOKENS_STRUCTURED)
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": schema.__name__, "schema": schema_dict},
        }
        res = await self._post(body)

        # 2) Server refused the schema → plain prompt, extract JSON ourselves.
        if res["status"] == 400:
            log.info("LocalLLM: server rejected schema for %s, retrying unconstrained",
                     schema.__name__)
            res = await self._post(self._body(full, system, _MAX_TOKENS_STRUCTURED))

        if res.get("error") and not res.get("text"):
            log.warning("LocalLLM: %s failed: %s", schema.__name__, res["error"])
            return None
        data = extract_json(res.get("text") or "")
        if not data:
            log.warning("LocalLLM: no JSON for %s", schema.__name__)
            return None
        try:
            return schema.model_validate(data)
        except Exception as e:  # noqa: BLE001
            log.warning("LocalLLM: schema validation failed for %s: %s",
                        schema.__name__, str(e)[:160])
            return None

    async def invoke_text(self, prompt: str) -> str:
        res = await self._post(self._body(prompt, None, _MAX_TOKENS_TEXT))
        if res.get("error") and not res.get("text"):
            log.warning("LocalLLM: text call failed: %s", res["error"])
        return res.get("text") or ""
