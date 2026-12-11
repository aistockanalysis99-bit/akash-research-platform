"""Signal Desk API — 24/7 news-driven paper signals (see engine/live/desk).

Mounted under /desk. Read endpoints are cheap DB reads; the three "run now"
endpoints start work in the background and return immediately, because a
cycle can take minutes on the local model.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Body, HTTPException

from engine.live.desk import config as desk_config
from engine.live.desk import engine as desk_engine
from engine.live.desk import rules as desk_rules
from engine.live.desk import stats as desk_stats
from engine.live.desk import store as desk_store
from engine.live.desk import universe as desk_universe

router = APIRouter(prefix="/desk", tags=["signal-desk"])

_bg: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _bg.add(task)
    task.add_done_callback(_bg.discard)


def _signal_row(s: dict[str, Any]) -> dict[str, Any]:
    for k in ("plan", "news_ids"):
        try:
            s[k] = json.loads(s.get(k) or ("{}" if k == "plan" else "[]"))
        except (TypeError, ValueError):
            s[k] = {} if k == "plan" else []
    return s


def _trade_row(t: dict[str, Any]) -> dict[str, Any]:
    if t.get("status") == "open" and t.get("last_price"):
        side = int(t["side"])
        t["unrealized_usd"] = round(desk_rules.pnl_usd(
            side, float(t["entry_price"]), float(t["last_price"]), int(t["qty"])), 2)
        t["unrealized_r"] = round(desk_rules.r_multiple(
            side, float(t["entry_price"]), float(t["last_price"]),
            float(t["init_stop_dist"])), 2)
    return t


@router.get("/status")
async def desk_status() -> dict[str, Any]:
    return await desk_engine.status()


@router.get("/overview")
async def desk_overview() -> dict[str, Any]:
    """One call for the whole page."""
    return {
        "status": await desk_engine.status(),
        "stats": desk_stats.summary(),
        "open_trades": [_trade_row(t) for t in desk_store.open_trades()],
        "closed_trades": desk_store.closed_trades(200),
        "signals": [_signal_row(s) for s in desk_store.signals(limit=60)],
        "universe": desk_store.current_universe(),
        "events": desk_store.recent_events(80),
        "settings": desk_config.get_all(),
    }


@router.get("/universe")
async def desk_universe_list() -> list[dict[str, Any]]:
    return desk_store.current_universe()


@router.post("/universe/refresh")
async def desk_universe_refresh() -> dict[str, Any]:
    _spawn(desk_universe.refresh())
    return {"started": True, "note": "re-ranking takes about a minute"}


@router.post("/scan")
async def desk_scan_now() -> dict[str, Any]:
    """Run one news cycle now (in the background)."""
    _spawn(desk_engine.news_cycle())
    return {"started": True}


@router.post("/mark")
async def desk_mark_now() -> dict[str, Any]:
    return await desk_engine.mark_cycle()


@router.get("/signals")
async def desk_signals(status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    return [_signal_row(s) for s in desk_store.signals(status, min(max(limit, 1), 500))]


@router.get("/trades")
async def desk_trades() -> dict[str, Any]:
    return {"open": [_trade_row(t) for t in desk_store.open_trades()],
            "closed": desk_store.closed_trades(500)}


@router.post("/trade/{trade_id}/close")
async def desk_close_trade(trade_id: int) -> dict[str, Any]:
    res = await desk_engine.close_trade_manual(trade_id)
    if not res.get("ok"):
        raise HTTPException(404, res.get("error") or "cannot close")
    return res


@router.get("/stats")
async def desk_stats_summary() -> dict[str, Any]:
    return desk_stats.summary()


@router.get("/events")
async def desk_events(limit: int = 100) -> list[dict[str, Any]]:
    return desk_store.recent_events(min(max(limit, 1), 500))


@router.get("/news")
async def desk_news(limit: int = 80) -> list[dict[str, Any]]:
    return desk_store.recent_news(min(max(limit, 1), 300))


@router.get("/settings")
async def desk_settings() -> dict[str, Any]:
    return desk_config.get_all()


@router.post("/settings")
async def desk_settings_update(changes: dict[str, Any] = Body(...)) -> dict[str, Any]:
    res = desk_config.update(changes)
    if res["errors"] and not res["applied"]:
        raise HTTPException(400, res["errors"])
    return {**res, "settings": desk_config.get_all()}
