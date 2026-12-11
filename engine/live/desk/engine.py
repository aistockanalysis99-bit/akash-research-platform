"""Signal Desk engine — the cycles the scheduler runs around the clock.

    news_cycle()      every ~2 min, 24/7: pull headlines for the watch list,
                      let the DGX triage them, deep-read the material ones and
                      turn qualifying verdicts into paper trades.
    mark_cycle()      every minute: fill waiting signals when a fair quote
                      appears, mark open trades, apply the exit rules.
    universe.refresh  every morning: re-rank the watch list.

PAPER ONLY. Nothing in this module can reach a broker.

Failure policy: the DGX is a home machine and may be offline. When the model
cannot be reached the news stays queued and is judged on a later cycle (if it
is still fresh). Exits never depend on the model — stops, targets and time
limits keep working from quotes alone.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ...data.fmp_client import FMPClient
from ..llm import local_llm
from . import brain, config, market, rules, store, universe

log = logging.getLogger(__name__)

NEWS_LOOKBACK_MIN = 90        # older than this when first seen = stale, never traded
FIRST_RUN_LOOKBACK_MIN = 30
MAX_TRIAGE_ITEMS = 80
MAX_DEEP_PER_CYCLE = 4        # matches the DGX's four request slots
MIN_STRENGTH = 6              # triage strength needed for a deep read
MIN_STRENGTH_HELD = 5         # lower bar when we already hold the stock
ADVERSE_MAX_ATR = 1.0         # don't enter if price ran this far AGAINST the news
SAME_STORY_HOURS = 8          # later reports of a story reuse its first price reference
STALE_FORCE_DAYS = 5          # past the deadline this long with no quote → forced close
UNIVERSE_RETRY_SECS = 900     # back-off after a failed watch-list build

# Headlines that are never worth a model call.
_JUNK = re.compile(
    r"class action|shareholder alert|lead plaintiff|investor alert|law (firm|offices)|"
    r"securities (fraud|litigation)|\$\s?1,?000 invested|^prediction:|"
    r"\breasons? to (buy|sell|own)\b|stocks? to (buy|watch|own)|should you buy|"
    r"millionaire|better buy:|is it too late to buy",
    re.IGNORECASE,
)

_running = {"news": False, "mark": False}
_earn_cache: dict[str, tuple[float, dict[str, Any]]] = {}   # symbol -> (fetched, data)


def _now_et() -> datetime:
    return rules.now_et()


def _et_str(dt: Optional[datetime] = None) -> str:
    return (dt or _now_et()).strftime("%A %Y-%m-%d %H:%M")


def _start_capital() -> float:
    """Paper capital the book started with. Frozen at the first trade so a
    later settings edit cannot rewrite the history of the equity curve."""
    frozen = store.get_state("start_capital")
    return float(frozen) if frozen else float(config.get("desk_paper_capital"))


def _equity() -> float:
    return _start_capital() + store.realized_pnl()


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #

async def _notify(text: str, symbol: Optional[str] = None) -> None:
    if not config.get("desk_telegram"):
        return
    try:
        from ..telegram import TelegramClient, telegram
        chat = config.get("desk_telegram_chat_id")
        client = TelegramClient(chat_id=chat) if chat else telegram()
        await client.send_message(text, kind="desk_signal", symbol=symbol)
    except Exception as e:  # noqa: BLE001 — a failed message must never stop the desk
        log.warning("desk: telegram failed: %s", e)


def _fmt_entry(t: dict[str, Any], sig: dict[str, Any]) -> str:
    side = "LONG" if t["side"] > 0 else "SHORT"
    return (
        f"SIGNAL DESK (paper) — {side} {t['symbol']}\n"
        f"Entry {t['entry_price']:.2f} x {t['qty']} sh\n"
        f"Stop {t['stop_price']:.2f} | Target {t['target_price']:.2f} | "
        f"Hold up to {t['deadline']}\n"
        f"Conviction {sig.get('conviction')}/10 — {sig.get('event_type') or 'news'}\n"
        f"{sig.get('thesis') or ''}"
    )


def _fmt_exit(t: dict[str, Any], price: float, reason: str, pnl: float, r: float) -> str:
    side = "LONG" if t["side"] > 0 else "SHORT"
    return (f"SIGNAL DESK (paper) — CLOSED {side} {t['symbol']}\n"
            f"{t['entry_price']:.2f} -> {price:.2f} ({reason.replace('_', ' ')})\n"
            f"P&L ${pnl:,.0f} ({r:+.2f}R)")


# --------------------------------------------------------------------------- #
# Opening and closing paper trades
# --------------------------------------------------------------------------- #

def _caps_block(symbol: str) -> Optional[str]:
    """Reason a NEW trade may not open right now, or None. No awaits inside —
    callers rely on check-then-insert being atomic on the event loop."""
    open_now = store.open_trades()
    if any(t["symbol"] == symbol for t in open_now):
        return "already holding this stock"
    if len(open_now) >= config.get("desk_max_open"):
        return f"maximum of {config.get('desk_max_open')} open trades reached"
    today = _now_et().date().isoformat()
    if store.trades_opened_on(today) >= config.get("desk_max_signals_per_day"):
        return f"daily cap of {config.get('desk_max_signals_per_day')} new trades reached"
    return None


async def _try_fill(sig: dict[str, Any], quote: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Try to turn a signal into a paper trade against `quote`.

    Returns {"status": "filled"|"pending"|"rejected", "reason": str, "trade_id"?}.
    "pending" = keep waiting (no live quote, wide spread, or price ran away);
    "rejected" = final.
    """
    side = int(sig["side"])
    symbol = sig["symbol"]
    atr_value = float(sig.get("atr") or 0)
    ref = float(sig.get("ref_price") or 0)
    plan0 = sig.get("plan") or {}

    if not market.still_fresh(quote):
        return {"status": "pending", "reason": "no live quote (market closed or feed stale)"}
    sp = rules.spread_pct(quote)
    if sp is None:
        return {"status": "pending", "reason": "no two-sided quote"}
    if sp > config.get("desk_max_spread_pct"):
        return {"status": "pending",
                "reason": f"spread {sp:.2f}% wider than {config.get('desk_max_spread_pct'):.2f}% limit"}
    mid = float(quote["mid"])
    ok, moved = rules.chase_check(side, ref, mid, atr_value, config.get("desk_chase_max_atr"))
    if not ok:
        return {"status": "pending",
                "reason": f"price already ran {moved:.2f} ATR since the news — waiting for a pullback"}
    if moved < -ADVERSE_MAX_ATR:
        return {"status": "pending",
                "reason": f"price moving {abs(moved):.2f} ATR against the news — market disagrees"}

    entry = rules.entry_fill(side, quote)
    # What is left of the expected move, measured from the real entry price.
    expected = sig.get("expected_move_pct")
    decision_px = float(plan0.get("decision_price") or 0)
    if expected is not None and decision_px > 0:
        expected = float(expected) - side * (entry - decision_px) / decision_px * 100.0
        if expected <= 0:
            return {"status": "rejected", "reason": "expected move already used up"}
    plan = rules.plan_trade(
        side, entry, atr_value, expected,
        stop_atr=config.get("desk_stop_atr"), target_atr=config.get("desk_target_atr"),
        min_reward_risk=config.get("desk_min_reward_risk"))
    if not plan["ok"]:
        return {"status": "rejected", "reason": plan["reason"]}
    qty = rules.size_position(
        _equity(), entry, plan["stop_dist"],
        risk_pct=config.get("desk_risk_pct"),
        max_position_pct=config.get("desk_max_position_pct"))
    if qty < 1:
        return {"status": "rejected", "reason": "position size rounds to zero"}

    # ---- atomic section: no awaits between the cap check and the insert ----
    block = _caps_block(symbol)
    if block:
        return {"status": "rejected", "reason": block}
    if store.get_state("start_capital") is None:
        store.set_state("start_capital", float(config.get("desk_paper_capital")))
    now = _now_et()
    hold = min(int(sig.get("horizon_days") or 10), config.get("desk_max_hold_days"))
    trade = {
        "signal_id": sig.get("id"), "symbol": symbol, "side": side, "qty": qty,
        "entry_price": round(entry, 4), "entry_session": rules.session(now),
        "entry_day": now.date().isoformat(),
        "deadline": rules.add_trading_days(now.date(), hold).isoformat(),
        "stop_price": plan["stop"], "init_stop_dist": plan["stop_dist"],
        "target_price": plan["target"], "thesis": sig.get("thesis"),
        "earnings_ack": plan0.get("earnings_ack"),
    }
    trade_id = store.add_trade(trade)
    # -------------------------------------------------------------------------
    trade["id"] = trade_id
    store.log_event(
        "entry",
        f"{'LONG' if side > 0 else 'SHORT'} {qty} {symbol} @ {entry:.2f} "
        f"(stop {plan['stop']:.2f}, target {plan['target']:.2f}, "
        f"{plan['reward_risk']:.2f}:1, {quote.get('source')} quote, spread {sp:.2f}%)",
        symbol, {"trade_id": trade_id, "plan": plan})
    await _notify(_fmt_entry(trade, sig), symbol)
    return {"status": "filled", "reason": "filled", "trade_id": trade_id,
            "plan": {**plan0, **plan, "entry": round(entry, 4), "qty": qty,
                     "spread_pct": round(sp, 3), "moved_atr_at_entry": round(moved, 2)}}


async def _close(trade: dict[str, Any], price: float, reason: str) -> Optional[dict[str, Any]]:
    """Book the exit. Returns None if the trade was already closed (two exits
    racing — a stop and a manual close, say — must never both book)."""
    side, qty = int(trade["side"]), int(trade["qty"])
    pnl = rules.pnl_usd(side, float(trade["entry_price"]), price, qty)
    r = rules.r_multiple(side, float(trade["entry_price"]), price,
                         float(trade["init_stop_dist"]))
    booked = store.close_trade(
        trade["id"], exit_price=round(price, 4),
        exit_at=store.utcnow(), exit_reason=reason,
        exit_session=rules.session(_now_et()),
        pnl_usd=round(pnl, 2), r_multiple=round(r, 3),
        last_price=round(price, 4), last_marked_at=store.utcnow())
    if not booked:
        return None
    store.log_event(
        "exit",
        f"closed {'LONG' if side > 0 else 'SHORT'} {trade['symbol']} @ {price:.2f} "
        f"({reason.replace('_', ' ')}): ${pnl:,.0f}, {r:+.2f}R",
        trade["symbol"], {"trade_id": trade["id"], "reason": reason})
    await _notify(_fmt_exit(trade, price, reason, pnl, r), trade["symbol"])
    return {"trade_id": trade["id"], "pnl_usd": round(pnl, 2), "r_multiple": round(r, 3),
            "exit_price": round(price, 4), "reason": reason}


async def close_trade_manual(trade_id: int) -> dict[str, Any]:
    """Close one open paper trade at the current live quote (or queue it for
    the next orderly quote if the market is shut or the book is too thin)."""
    trade = store.get_trade(trade_id)
    if not trade or trade["status"] != "open":
        return {"ok": False, "error": "no open trade with that id"}
    async with FMPClient() as raw:
        q = (await market.quotes(raw, [trade["symbol"]])).get(trade["symbol"])
    sp = rules.spread_pct(q) if market.still_fresh(q) else None
    if sp is None or sp > config.get("desk_max_exit_spread_pct"):
        store.update_trade(trade_id, exit_requested="manual")
        return {"ok": True, "queued": True,
                "note": "no fair quote right now — it will close at the next one"}
    res = await _close(trade, rules.exit_fill(int(trade["side"]), q), "manual")
    if res is None:
        return {"ok": False, "error": "that trade has just been closed already"}
    return {"ok": True, "queued": False, **res}


# --------------------------------------------------------------------------- #
# Deciding on one flagged stock
# --------------------------------------------------------------------------- #

def _is_earnings_event(*texts: Optional[str]) -> bool:
    blob = " ".join(t or "" for t in texts).lower()
    return any(w in blob for w in ("earning", "results", "guidance", "quarter"))


def _print_is_the_news(earn: dict[str, Any], *event_texts: Optional[str]) -> bool:
    """True only when the pending earnings date is TODAY OR EARLIER and the
    flagged news is itself about earnings — i.e. the company has just reported
    and the data feed has not caught up. A print still in the future is never
    waved through, whatever the headline says."""
    nxt = earn.get("next")
    return bool(nxt and nxt <= _now_et().date().isoformat()
                and _is_earnings_event(*event_texts))


async def _decide(raw: FMPClient, symbol: str, tri: brain.TriageItem,
                  trigger: list[dict[str, Any]], uni_row: dict[str, Any],
                  quote: Optional[dict[str, Any]],
                  earn: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Deep-read one stock and act on the verdict. Returns a summary row."""
    ids = [it["id"] for it in trigger]
    bars = await market.daily_bars(raw, symbol)
    atr_value = rules.atr(bars) or float(uni_row.get("atr") or 0)
    price = (quote or {}).get("mid") or (quote or {}).get("last") or uni_row.get("price")
    prev_close = (quote or {}).get("prev_close") or (float(bars[-1]["close"]) if bars else None)

    # Price reference for "how far has it already run". A story re-reported by
    # another outlet must NOT get a fresh reference (that would hide the run
    # and let the desk chase the top), so reuse the first one from this story.
    since = (datetime.now(timezone.utc) - timedelta(hours=SAME_STORY_HOURS)
             ).strftime("%Y-%m-%dT%H:%M:%SZ")
    earlier = store.signals_since(symbol, since)
    first_ref = next((float(e["ref_price"]) for e in earlier if e.get("ref_price")), None)
    if first_ref:
        ref = first_ref
    else:
        first_pub = min(it["published_et"] for it in trigger)
        ref = await market.ref_price_before(raw, symbol, first_pub, prev_close)
    moved_pct = ((price - ref) / ref * 100.0) if price and ref else None
    earlier_calls = "\n".join(
        f"- {e['created_at'][11:16]} UTC: {e['status']}"
        f"{' long' if e['side'] > 0 else ' short' if e['side'] < 0 else ''}, "
        f"conviction {e['conviction']}/10 — {(e.get('thesis') or '')[:240]}"
        for e in earlier[-3:])

    earn_known = earn is not None
    earn = earn or {}
    ctx = {
        "price": round(price, 2) if price else None, "prev_close": prev_close,
        "ref_price": round(ref, 2) if ref else None, "moved_pct": moved_pct,
        "atr": atr_value, "atr_pct": (atr_value / price * 100.0) if price and atr_value else None,
        "session": rules.session(_now_et()), "bars": bars,
        "earnings_next": earn.get("next") if earn_known else "unknown (lookup failed)",
        "earnings_last": earn.get("last"),
        "allow_short": config.get("desk_allow_short"),
        "position": next((t for t in store.open_trades() if t["symbol"] == symbol), None),
        "earlier_calls": earlier_calls,
    }
    seen_ids = set(ids)
    older = [h for h in store.news_for_symbol(symbol, 25) if h["id"] not in seen_ids]
    t0 = time.monotonic()
    verdict = await brain.deep_read(symbol, trigger, older, ctx, _et_str())
    secs = round(time.monotonic() - t0)
    if verdict is None:
        # Leave the items queued so a later cycle can retry while still fresh.
        store.mark_news(ids, "pending", "deep read failed — will retry")
        store.log_event("brain", "deep read failed (model busy, unreachable or invalid output)",
                        symbol)
        return {"symbol": symbol, "outcome": "brain_failed"}

    # The read took a minute or more. Everything decided from here on must use
    # the world as it is NOW, not as it was before the read: a fresh quote (the
    # old one would hand out a fill the market no longer offers) and the
    # current position (a waiting signal may have filled meanwhile).
    quote = (await market.quotes(raw, [symbol])).get(symbol)
    position = next((t for t in store.open_trades() if t["symbol"] == symbol), None)

    store.mark_news(ids, "material", f"{verdict.action} {verdict.conviction}/10")
    store.log_event(
        "verdict",
        f"{verdict.action.upper()} conviction {verdict.conviction}/10, expects "
        f"{verdict.expected_move_pct:.1f}% more ({verdict.already_priced} priced) "
        f"[{secs}s] — {verdict.thesis}",
        symbol, {"verdict": verdict.model_dump(), "secs": secs})

    side = {"long": rules.LONG, "short": rules.SHORT}.get(verdict.action, 0)
    base_sig = {
        "symbol": symbol, "conviction": verdict.conviction,
        "event_type": verdict.event_type or tri.event_type, "thesis": verdict.thesis,
        "expected_move_pct": verdict.expected_move_pct,
        "horizon_days": verdict.horizon_days, "key_risk": verdict.key_risk,
        "invalidation": verdict.invalidation, "news_ids": ids,
        "ref_price": ref, "atr": atr_value, "side": side,
    }

    def record(status: str, reason: str = "", plan: Optional[dict] = None,
               expires: Optional[str] = None) -> int:
        return store.add_signal({**base_sig, "status": status, "reject_reason": reason,
                                 "plan": plan or {}, "expires_at": expires})

    # Newer news always overrides a signal still waiting to fill on this stock.
    if store.supersede_pending(symbol, f"overtaken by newer news ({verdict.action})"):
        store.log_event("superseded", "an earlier waiting signal was cancelled by newer news",
                        symbol)

    # ---- already holding this stock ----------------------------------------
    if position:
        opposite = side and side != int(position["side"])
        if verdict.action == "exit" or (
                opposite and verdict.conviction >= config.get("desk_min_conviction")):
            store.update_trade(position["id"], exit_requested="news_exit")
            record("exit_call", "news breaks the thesis of the open trade")
            store.log_event("exit_call", "news breaks the open trade's thesis — closing at next quote",
                            symbol)
            return {"symbol": symbol, "outcome": "exit_requested"}
        record("passed", "already holding — no change")
        return {"symbol": symbol, "outcome": "held"}

    # ---- no position --------------------------------------------------------
    if verdict.action in ("pass", "exit"):
        record("passed", "analysis says no trade")
        return {"symbol": symbol, "outcome": "passed"}
    if side == rules.SHORT and not config.get("desk_allow_short"):
        record("rejected", "short selling is switched off")
        return {"symbol": symbol, "outcome": "rejected"}
    if verdict.conviction < config.get("desk_min_conviction"):
        record("rejected", f"conviction {verdict.conviction} below the "
                           f"{config.get('desk_min_conviction')} minimum")
        return {"symbol": symbol, "outcome": "rejected"}
    if not atr_value or not ref or not price:
        record("rejected", "missing price or volatility data")
        return {"symbol": symbol, "outcome": "rejected"}
    if not earn_known:
        record("rejected", "earnings calendar unavailable — cannot rule out a print")
        return {"symbol": symbol, "outcome": "rejected"}
    just_reported = _print_is_the_news(earn, verdict.event_type, tri.event_type)
    if market.earnings_blackout(earn.get("next")) and not just_reported:
        record("rejected", f"earnings due {earn.get('next')} — a gap we cannot trade")
        return {"symbol": symbol, "outcome": "rejected"}
    block = _caps_block(symbol)
    if block:
        record("rejected", block)
        return {"symbol": symbol, "outcome": "rejected"}

    decision_px = (quote or {}).get("mid") or price
    plan = {"decision_price": decision_px,
            "earnings_ack": earn.get("next") if just_reported else None}
    sig = {**base_sig, "plan": plan}
    res = await _try_fill(sig, quote)
    if res["status"] == "filled":
        sid = record("filled", "", res["plan"])
        store.update_signal(sid, trade_id=res["trade_id"])
        store.update_trade(res["trade_id"], signal_id=sid)
    elif res["status"] == "pending":
        expires = (datetime.now(timezone.utc)
                   + timedelta(minutes=config.get("desk_pending_minutes"))
                   ).strftime("%Y-%m-%dT%H:%M:%SZ")
        record("pending", res["reason"], plan, expires)
        store.log_event("pending", f"signal waiting: {res['reason']}", symbol)
    else:
        record("rejected", res["reason"], plan)
        store.log_event("rejected", f"signal rejected: {res['reason']}", symbol)
    return {"symbol": symbol, "outcome": res["status"], "reason": res.get("reason")}


# --------------------------------------------------------------------------- #
# News cycle
# --------------------------------------------------------------------------- #

async def news_cycle() -> dict[str, Any]:
    """One pass: fetch → triage → deep read → act. Safe to call any time."""
    if _running["news"]:
        return {"skipped": "previous news cycle still running"}
    if not config.get("desk_enabled"):
        return {"skipped": "desk disabled"}
    if not local_llm.is_configured():
        store.set_state("brain", {"ok": False, "error": "DGX not configured (LOCAL_LLM_* env vars)"})
        return {"skipped": "local model not configured"}
    _running["news"] = True
    t_start = time.monotonic()
    summary: dict[str, Any] = {"at": store.utcnow()}
    try:
        uni = store.current_universe()
        if not uni:
            # Building the list costs ~180 data calls; don't hammer on failure.
            if time.time() < float(store.get_state("universe_retry_at") or 0):
                return {"skipped": "watch list not built yet — retrying shortly"}
            res = await universe.refresh()
            if not res.get("ok"):
                store.set_state("universe_retry_at", time.time() + UNIVERSE_RETRY_SECS)
            uni = store.current_universe()
        uni_by = {r["symbol"]: r for r in uni}
        held = [t["symbol"] for t in store.open_trades()]
        symbols = sorted(set(uni_by) | set(held))
        if not symbols:
            return {"skipped": "empty watch list"}

        first_run = store.news_count() == 0
        async with FMPClient() as raw:
            fetched = await market.fetch_news(raw, symbols)
            fresh = store.add_news(fetched)
            summary["fetched"], summary["new"] = len(fetched), len(fresh)

            lookback = FIRST_RUN_LOOKBACK_MIN if first_run else NEWS_LOOKBACK_MIN
            cutoff = (_now_et() - timedelta(minutes=lookback)).strftime("%Y-%m-%d %H:%M:%S")
            queue = store.pending_news(symbols)
            stale = [n["id"] for n in queue if (n["published_et"] or "") < cutoff]
            store.mark_news(stale, "stale", "too old when first seen")
            queue = [n for n in queue if n["id"] not in set(stale)]
            junk = [n["id"] for n in queue if _JUNK.search(n.get("title") or "")]
            store.mark_news(junk, "noise", "auto-filter: not company news")
            queue = [n for n in queue if n["id"] not in set(junk)]
            if len(queue) > MAX_TRIAGE_ITEMS:
                # Held stocks first (their news can break an open trade), then
                # newest. The overflow stays queued for the next cycle and
                # simply expires if it is still unread after the look-back.
                queue.sort(key=lambda n: (n["symbol"] not in held, ), )
                queue = queue[:MAX_TRIAGE_ITEMS]
            summary["to_triage"] = len(queue)
            if not queue:
                return summary

            q = await market.quotes(raw, sorted({n["symbol"] for n in queue}))
            stock_ctx = {
                s: {"price": (q.get(s) or {}).get("mid") or uni_by.get(s, {}).get("price"),
                    "change_pct": (q.get(s) or {}).get("change_pct"),
                    "atr_pct": uni_by.get(s, {}).get("atr_pct")}
                for s in {n["symbol"] for n in queue}}

            t0 = time.monotonic()
            result = await brain.triage(queue, stock_ctx, _et_str())
            tri_secs = round(time.monotonic() - t0)
            if result is None:
                store.set_state("brain", {"ok": False, "error": "triage call failed",
                                          "at": store.utcnow()})
                store.log_event("brain", f"triage failed — {len(queue)} items stay queued")
                summary["error"] = "brain unreachable"
                return summary
            store.set_state("brain", {"ok": True, "at": store.utcnow(),
                                      "triage_secs": tri_secs, "items": len(queue)})

            by_symbol: dict[str, list[dict[str, Any]]] = {}
            for n in queue:
                by_symbol.setdefault(n["symbol"], []).append(n)
            flagged: list[tuple[brain.TriageItem, list[dict[str, Any]]]] = []
            judged: set[int] = set()
            for item in result.items:
                sym = item.symbol.upper().strip()
                rows = by_symbol.get(sym)
                if not rows:
                    continue
                bar = MIN_STRENGTH_HELD if sym in held else MIN_STRENGTH
                is_trade = item.material and item.strength >= bar and (
                    item.direction != "none" or sym in held)
                if is_trade:
                    valid = {r["id"] for r in rows}
                    trig = [r for r in rows if r["id"] in set(item.news_ids) & valid] or rows
                    item.symbol = sym
                    flagged.append((item, trig))
                    # the symbol's other items this cycle are the same story or noise
                    store.mark_news([r["id"] for r in rows if r not in trig], "noise",
                                    "same cycle, not the trigger")
                else:
                    store.mark_news([r["id"] for r in rows], "noise", item.reason)
                judged.update(r["id"] for r in rows)
            # Stocks the model left out of its answer were not judged. Give
            # them one more cycle rather than silently calling them noise.
            missed = [n for n in queue if n["id"] not in judged]
            store.mark_news([n["id"] for n in missed
                             if (n.get("triage_note") or "").startswith("omitted")],
                            "noise", "left out of the triage answer twice")
            store.mark_news([n["id"] for n in missed
                             if not (n.get("triage_note") or "").startswith("omitted")],
                            "pending", "omitted by triage once — retrying")

            # Stocks we hold go first: their news can break an open trade.
            flagged.sort(key=lambda p: (p[0].symbol not in held, -p[0].strength))
            for item, trig in flagged[MAX_DEEP_PER_CYCLE:]:
                store.mark_news([r["id"] for r in trig], "pending",
                                "deferred: deep-read limit this cycle")
            flagged = flagged[:MAX_DEEP_PER_CYCLE]
            summary["flagged"] = [f"{i.symbol}:{i.direction}:{i.strength}" for i, _ in flagged]
            store.log_event(
                "triage",
                f"{len(queue)} new headlines on {len(by_symbol)} stocks in {tri_secs}s → "
                + (", ".join(f"{i.symbol} ({i.direction}, {i.strength}/10: {i.reason})"
                             for i, _ in flagged) if flagged else "nothing material"))
            if not flagged:
                return summary

            syms = [i.symbol for i, _ in flagged]
            quotes_now = await market.quotes(raw, syms)
            earn = await market.earnings_map(raw, syms)
            outcomes = await asyncio.gather(*[
                _decide(raw, i.symbol, i, trig, uni_by.get(i.symbol, {}),
                        quotes_now.get(i.symbol), earn.get(i.symbol))
                for i, trig in flagged], return_exceptions=True)
            summary["outcomes"] = [
                o if isinstance(o, dict) else {"error": str(o)[:200]} for o in outcomes]
            for o in outcomes:
                if isinstance(o, Exception):
                    log.exception("desk: decide failed", exc_info=o)
                    store.log_event("error", f"decision step failed: {str(o)[:200]}")
        return summary
    except Exception as e:  # noqa: BLE001 — the desk must survive any one bad cycle
        log.exception("desk: news cycle failed")
        store.log_event("error", f"news cycle failed: {str(e)[:300]}")
        summary["error"] = str(e)[:300]
        return summary
    finally:
        summary["secs"] = round(time.monotonic() - t_start, 1)
        store.set_state("news_cycle", summary)
        _running["news"] = False


# --------------------------------------------------------------------------- #
# Mark cycle
# --------------------------------------------------------------------------- #

async def _earnings_for(raw: FMPClient, symbols: list[str]) -> dict[str, Optional[dict[str, Any]]]:
    """Earnings dates for held stocks, refreshed every 3 hours. A FAILED lookup
    is never cached: the last good answer is reused, so a data hiccup the
    afternoon before a print cannot switch the pre-earnings exit off."""
    now = time.time()
    need = [s for s in symbols
            if s not in _earn_cache or now - _earn_cache[s][0] > 3 * 3600]
    if need:
        for sym, data in (await market.earnings_map(raw, need)).items():
            if data is not None:
                _earn_cache[sym] = (now, data)
    return {s: (_earn_cache[s][1] if s in _earn_cache else None) for s in symbols}


def _pre_earnings_exit(trade: dict[str, Any], next_date: Optional[str], now: datetime) -> bool:
    """Close before an unreported earnings print: any time on the day itself,
    or from 15:30 ET on the weekday before."""
    if not next_date or next_date == trade.get("earnings_ack"):
        return False
    today = now.date().isoformat()
    if next_date == today:
        return True
    if market.earnings_blackout(next_date, now.date()) and now.weekday() < 5:
        return now.time() >= datetime.strptime("15:30", "%H:%M").time()
    return False


async def _mark_trade(t: dict[str, Any], quote: Optional[dict[str, Any]],
                      earn: Optional[dict[str, Any]], now: datetime) -> bool:
    """Mark one open trade and apply the exit rules. True if it closed."""
    side = int(t["side"])
    if not market.still_fresh(quote) or rules.spread_pct(quote) is None:
        # No tradable quote (market shut, halt, delisting). Normally: hold.
        # But a trade that is days past its deadline with no quote at all would
        # otherwise sit open forever and block a slot — book it at the last
        # known price and flag it clearly.
        limit = (datetime.strptime(str(t["deadline"]), "%Y-%m-%d").date()
                 + timedelta(days=STALE_FORCE_DAYS))
        if now.date() > limit and t.get("last_price"):
            store.log_event("error", "no quote for days past the deadline — closing at the "
                                     "last known price; treat this result with caution",
                            t["symbol"])
            return bool(await _close(t, float(t["last_price"]), "stale_forced"))
        return False
    mid = float(quote["mid"])
    r_mid = rules.r_multiple(side, float(t["entry_price"]), mid, float(t["init_stop_dist"]))
    store.update_trade(
        t["id"], last_price=round(mid, 4), last_marked_at=store.utcnow(),
        mfe_r=round(max(float(t.get("mfe_r") or 0), r_mid), 3),
        mae_r=round(min(float(t.get("mae_r") or 0), r_mid), 3))
    act = rules.evaluate_exit(
        t, quote, now,
        breakeven_r=config.get("desk_breakeven_r"),
        quick_profit_r=config.get("desk_quick_profit_r"),
        eod_profit_r=config.get("desk_eod_profit_r"),
        max_exit_spread_pct=config.get("desk_max_exit_spread_pct"),
        earnings_exit=_pre_earnings_exit(t, (earn or {}).get("next"), now),
        exit_requested=t.get("exit_requested"))
    if not act:
        return False
    if act["action"] == "exit":
        return bool(await _close(t, act["price"], act["reason"]))
    store.update_trade(t["id"], stop_price=act["stop"], breakeven_done=1)
    store.log_event("stop_moved", f"stop moved to entry {act['stop']:.2f} "
                                  f"(trade is up {r_mid:.2f}R)", t["symbol"])
    return False


async def _work_pending(s: dict[str, Any], quote: Optional[dict[str, Any]]) -> str:
    """Try to fill one waiting signal. Returns filled / expired / rejected / waiting."""
    if s.get("expires_at") and store.utcnow() > s["expires_at"]:
        store.update_signal(s["id"], status="expired",
                            reject_reason=(s.get("reject_reason") or "")
                            + " — expired without a fair entry")
        store.log_event("expired", "waiting signal expired without a fair entry", s["symbol"])
        return "expired"
    try:
        s["plan"] = json.loads(s.get("plan") or "{}")
    except (TypeError, ValueError):
        s["plan"] = {}
    res = await _try_fill(s, quote)
    if res["status"] == "filled":
        store.update_signal(s["id"], status="filled", reject_reason="",
                            trade_id=res["trade_id"], plan=res["plan"])
        return "filled"
    if res["status"] == "rejected":
        store.update_signal(s["id"], status="rejected", reject_reason=res["reason"])
        store.log_event("rejected", f"waiting signal rejected: {res['reason']}", s["symbol"])
        return "rejected"
    store.update_signal(s["id"], reject_reason=res["reason"])
    return "waiting"


async def mark_cycle() -> dict[str, Any]:
    """Apply exit rules to open trades, then fill waiting signals.

    Exits run first and every trade / signal is handled in its own try-block:
    one bad row must never stop the others from being protected.
    """
    if _running["mark"]:
        return {"skipped": "previous mark cycle still running"}
    if not config.get("desk_enabled"):
        return {"skipped": "desk disabled"}
    _running["mark"] = True
    out: dict[str, Any] = {"at": store.utcnow(), "filled": 0, "expired": 0, "closed": 0}
    try:
        trades = store.open_trades()
        pending = store.signals("pending")
        out["open"], out["pending"] = len(trades), len(pending)
        if not trades and not pending:
            return out
        symbols = sorted({t["symbol"] for t in trades} | {s["symbol"] for s in pending})
        async with FMPClient() as raw:
            q = await market.quotes(raw, symbols)
            earn = await _earnings_for(raw, [t["symbol"] for t in trades]) if trades else {}

        now = _now_et()
        errors = 0
        for t in trades:
            try:
                if await _mark_trade(t, q.get(t["symbol"]), earn.get(t["symbol"]), now):
                    out["closed"] += 1
            except Exception as e:  # noqa: BLE001
                errors += 1
                log.exception("desk: marking trade %s failed", t.get("id"))
                store.log_event("error", f"could not mark trade: {str(e)[:200]}", t["symbol"])
        for s in pending:
            try:
                res = await _work_pending(s, q.get(s["symbol"]))
                if res in ("filled", "expired"):
                    out[res] += 1
            except Exception as e:  # noqa: BLE001
                errors += 1
                log.exception("desk: pending signal %s failed", s.get("id"))
                store.log_event("error", f"could not process waiting signal: {str(e)[:200]}",
                                s["symbol"])
        if errors:
            out["error"] = f"{errors} item(s) failed — see the activity log"
        return out
    except Exception as e:  # noqa: BLE001
        log.exception("desk: mark cycle failed")
        store.log_event("error", f"mark cycle failed: {str(e)[:300]}")
        out["error"] = str(e)[:300]
        return out
    finally:
        store.set_state("mark_cycle", out)
        _running["mark"] = False


async def daily_maintenance() -> dict[str, Any]:
    """Morning job: re-rank the watch list and trim old rows."""
    res = await universe.refresh()
    store.prune_events()
    store.prune_news()
    return res


async def status() -> dict[str, Any]:
    """Everything the UI header needs in one call."""
    state = store.all_state()
    now = _now_et()
    return {
        "enabled": config.get("desk_enabled"),
        "paper_only": True,
        "now_et": now.strftime("%Y-%m-%d %H:%M"),
        "session": rules.session(now),
        "brain": await local_llm.health(timeout=6.0),
        "last_brain_call": (state.get("brain") or {}).get("value"),
        "news_cycle": (state.get("news_cycle") or {}).get("value"),
        "mark_cycle": (state.get("mark_cycle") or {}).get("value"),
        "universe": (state.get("universe") or {}).get("value"),
        "running": dict(_running),
        "open_trades": len(store.open_trades()),
        "pending_signals": len(store.signals("pending")),
        "equity": round(_equity(), 2),
    }
