"""Signal Desk Telegram messages, optionally into a dedicated forum topic.

When the alert group has Topics switched on, the desk creates ONE topic for
itself and posts every desk message there, so they do not mix with the rest
of the platform's alerts.

Rules this module keeps:
  * It only ever posts to a chat the platform already allows (the passcode
    allow-list, or the legacy fixed chat). A topic never widens who is reached.
  * The topic is created at most once. Its id lives in desk state, not in the
    editable settings, so a settings edit cannot spawn extra topics.
  * If the topic cannot be created or a post into it fails, the message still
    goes out the normal way — a notification is never lost to a topic problem.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

import httpx

from ..telegram import MAX_MESSAGE_LEN, TELEGRAM_METHOD_API, TelegramClient
from . import config, store

log = logging.getLogger(__name__)

KIND = "desk_signal"
RETRY_SECS = 900          # after a failed topic set-up, wait this long before retrying
_HTTP_TIMEOUT = 20.0


def _state(key: str) -> Optional[dict[str, Any]]:
    val = store.get_state(key)
    return val if isinstance(val, dict) else None


def topic() -> Optional[dict[str, Any]]:
    """The desk's topic, if one has been created: {chat, thread_id, name, ...}."""
    t = _state("telegram_topic")
    return t if t and t.get("thread_id") and t.get("chat") else None


def status() -> dict[str, Any]:
    """What the UI shows. Never includes a chat id or the token."""
    t = topic()
    err = _state("telegram_topic_error")
    return {
        "on": bool(config.get("desk_telegram")),
        "use_topic": bool(config.get("desk_telegram_use_topic")),
        "topic": ({"name": t.get("name"), "group": t.get("chat_title"),
                   "created_at": t.get("created_at")} if t else None),
        "error": (err or {}).get("error") if not t else None,
    }


async def _call(client: TelegramClient, method: str, **params: Any) -> dict[str, Any]:
    """One Bot API call. Returns Telegram's JSON, or {ok: False, description}."""
    url = TELEGRAM_METHOD_API.format(token=client.token, method=method)
    err = "no answer from Telegram"
    for attempt in range(2):            # one retry: a network blip must not lose a message
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as http:
                r = await http.post(url, json=params)
            data = r.json()
            if isinstance(data, dict) and (data.get("ok") or r.status_code < 500):
                return data
            err = f"HTTP {r.status_code} from Telegram"
        except Exception as e:  # noqa: BLE001 — the token must never be echoed
            err = f"{type(e).__name__} calling Telegram"
        if attempt == 0:
            await asyncio.sleep(1.0)
    return {"ok": False, "description": err}


def _targets(client: TelegramClient) -> list[str]:
    """Chats the platform allows this message to reach."""
    chat = config.get("desk_telegram_chat_id")
    if chat:
        client = TelegramClient(chat_id=chat)
    return [str(c) for c in client.resolve_targets(KIND)]


def _fail(msg: str) -> dict[str, Any]:
    prev = _state("telegram_topic_error") or {}
    store.set_state("telegram_topic_error", {"error": msg, "retry_at": time.time() + RETRY_SECS})
    if prev.get("error") != msg:
        store.log_event("telegram", f"could not set up the Telegram topic: {msg}")
    return {"ok": False, "error": msg}


async def ensure_topic(force_retry: bool = False) -> dict[str, Any]:
    """Create the desk's topic if it is wanted and does not exist yet.

    Cheap when there is nothing to do, so it is safe to call every minute.
    """
    if not (config.get("desk_telegram") and config.get("desk_telegram_use_topic")):
        return {"ok": False, "skipped": "topic not requested"}
    existing = topic()
    if existing:
        return {"ok": True, "existing": True, "name": existing.get("name")}
    err = _state("telegram_topic_error") or {}
    if not force_retry and time.time() < float(err.get("retry_at") or 0):
        return {"ok": False, "error": err.get("error"), "skipped": "waiting to retry"}

    client = TelegramClient()
    if not client.enabled:
        return _fail("Telegram is not configured on this server")
    targets = _targets(client)
    if not targets:
        return _fail("no authorised Telegram chat to post to")

    # Find the one allowed chat that is a group with Topics switched on.
    forums: list[tuple[str, str]] = []
    seen: list[str] = []
    for chat in targets:
        info = await _call(client, "getChat", chat_id=chat)
        if not info.get("ok"):
            seen.append(f"a chat Telegram would not open ({info.get('description')})")
            continue
        res = info.get("result") or {}
        title = res.get("title") or res.get("username") or res.get("type") or "chat"
        if res.get("is_forum"):
            forums.append((chat, title))
        else:
            seen.append(f"'{title}' ({res.get('type')}, Topics off)")
    if not forums:
        return _fail("no authorised chat has Topics switched on — found " + "; ".join(seen))
    if len(forums) > 1:
        return _fail("more than one authorised group has Topics on ("
                     + ", ".join(t for _, t in forums)
                     + ") — set the desk's Telegram chat to choose one")
    chat, title = forums[0]

    # A bot token is "<bot id>:<secret>", so the id needs no extra API call.
    try:
        bot_id: Optional[int] = int(str(client.token).split(":", 1)[0])
    except ValueError:
        bot_id = ((await _call(client, "getMe")).get("result") or {}).get("id")
    member = await _call(client, "getChatMember", chat_id=chat, user_id=bot_id)
    if not member.get("ok"):
        return _fail(f"could not check the bot's rights in '{title}': "
                     f"{member.get('description')}")
    m = member.get("result") or {}
    if m.get("status") != "creator" and not (
            m.get("status") == "administrator" and m.get("can_manage_topics")):
        return _fail(f"the bot is not allowed to create topics in '{title}' — make it an "
                     "admin of the group with the 'Manage Topics' permission")

    name = (config.get("desk_telegram_topic_name") or "Signal Desk")[:120]
    made = await _call(client, "createForumTopic", chat_id=chat, name=name)
    thread_id = (made.get("result") or {}).get("message_thread_id")
    if not made.get("ok") or not thread_id:
        return _fail(f"Telegram refused to create the topic in '{title}': "
                     f"{made.get('description')}")
    store.set_state("telegram_topic", {"chat": chat, "thread_id": int(thread_id), "name": name,
                                       "chat_title": title, "created_at": store.utcnow()})
    store.set_state("telegram_topic_error", {})
    store.log_event("telegram", f"created the '{name}' topic in '{title}' — "
                                "desk messages now go there")
    return {"ok": True, "existing": False, "name": name, "group": title}


async def send(text: str, symbol: Optional[str] = None) -> bool:
    """Send one desk message: into the desk's topic when there is one,
    otherwise (or if that fails) the normal way. Never raises."""
    if not config.get("desk_telegram"):
        return False
    try:
        client = TelegramClient()
        body = text[:MAX_MESSAGE_LEN]
        t = topic() if config.get("desk_telegram_use_topic") else None
        if t and client.enabled and str(t["chat"]) in _targets(client):
            res = await _call(client, "sendMessage", chat_id=t["chat"], text=body,
                              message_thread_id=int(t["thread_id"]))
            if res.get("ok"):
                client._log(KIND, symbol, body, success=True, error=None)
                return True
            desc = str(res.get("description") or "")
            log.warning("desk: post into the Telegram topic failed: %s", desc)
            if "thread not found" in desc.lower() or "topic" in desc.lower():
                # The topic was deleted or closed: forget it so it is made again.
                store.set_state("telegram_topic", {})
                store.log_event("telegram", f"the desk's Telegram topic is gone ({desc}) — "
                                            "it will be created again")
        chat = config.get("desk_telegram_chat_id")
        fallback = TelegramClient(chat_id=chat) if chat else client
        return await fallback.send_message(text, kind=KIND, symbol=symbol)
    except Exception as e:  # noqa: BLE001 — a failed message must never stop the desk
        log.warning("desk: telegram failed: %s", e)
        return False
