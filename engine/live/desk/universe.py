"""Signal Desk universe — which 20-30 stocks are worth watching right now.

Re-ranked every morning. The goal is not "good companies" but "stocks likely
to MOVE, in a way that can actually be traded":

    35%  daily range      ATR as % of price — how much it moves
    25%  catchable share  how much of that move happens while the market is
                          open rather than as an overnight gap
    20%  volume heat      last 5 days' volume vs the 60-day norm
    10%  news flow        headline count over the last ~2 days
    10%  catalyst         reported earnings in the last 5 days (drift), or an
                          earnings date 2-7 days out (run-up)

Hard floors (price, average $ volume) keep it to names liquid enough to enter,
exit and short without moving the price. Stocks with an open paper trade stay
on the list regardless, so exit-relevant news is never missed.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional

from ...data.fmp_client import FMPClient
from ...data.universe import SP100, get_universe_async
from . import config, market, rules, store

log = logging.getLogger(__name__)

WEIGHTS = {"atr_pct": 0.35, "intraday_share": 0.25, "rel_volume": 0.20,
           "news_count": 0.10, "catalyst": 0.10}
PREFILTER_TOP = 150          # only the most-traded names get the full work-up


def _catalyst(earn: dict[str, Any], today: date) -> tuple[float, str]:
    last, nxt = earn.get("last"), earn.get("next")
    try:
        if last and 0 <= (today - date.fromisoformat(last)).days <= 5:
            return 1.0, f"reported earnings {last}"
        if nxt and 2 <= (date.fromisoformat(nxt) - today).days <= 7:
            return 1.0, f"earnings due {nxt}"
    except ValueError:
        pass
    return 0.0, ""


async def _candidates(raw: FMPClient) -> list[str]:
    try:
        syms = await get_universe_async("sp500")
    except Exception as e:  # noqa: BLE001
        log.warning("desk.universe: S&P 500 list unavailable (%s) — using S&P 100", e)
        syms = list(SP100)
    return sorted({s.upper() for s in syms if s})


async def rank(raw: FMPClient) -> list[dict[str, Any]]:
    """Score every liquid candidate. Returns rows sorted best first (no cut)."""
    min_price = config.get("desk_min_price")
    min_dv = config.get("desk_min_dollar_vol_m") * 1_000_000
    today = datetime.now(rules.ET).date()

    symbols = await _candidates(raw)
    q = await market.quotes(raw, symbols)
    # Cheap pre-filter on yesterday's turnover so only ~150 names need bars.
    liquid = sorted(
        (s for s in symbols if (q.get(s, {}).get("last") or 0) >= min_price),
        key=lambda s: -(q[s]["last"] or 0),
    )
    # Turnover needs volume, which the quote dict does not carry — rank by a
    # second cheap call instead of 500 bar downloads.
    turnover = await _turnover(raw, liquid)
    liquid.sort(key=lambda s: -turnover.get(s, 0.0))
    shortlist = liquid[:PREFILTER_TOP]

    bars_list = await asyncio.gather(*[market.daily_bars(raw, s) for s in shortlist])
    earn = await market.earnings_calendar_map(raw, shortlist)
    news = await market.fetch_news(raw, shortlist)
    cutoff = (datetime.now(rules.ET) - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    news_count: dict[str, int] = {}
    for it in news:
        if it["published_et"] >= cutoff:
            news_count[it["symbol"]] = news_count.get(it["symbol"], 0) + 1

    rows: dict[str, dict[str, Any]] = {}
    for sym, bars in zip(shortlist, bars_list):
        if len(bars) < 25:
            continue
        a = rules.atr(bars)
        close = float(bars[-1]["close"])
        dv = rules.avg_dollar_volume(bars)
        if not a or close < min_price or not dv or dv < min_dv:
            continue
        cat, cat_note = _catalyst(earn.get(sym, {}), today)
        rows[sym] = {
            "symbol": sym, "price": round(close, 2), "atr": round(a, 4),
            "atr_pct": round(a / close * 100, 3),
            "intraday_share": rules.intraday_share(bars),
            "rel_volume": rules.rel_volume(bars),
            "dollar_vol": round(dv),
            "news_count": news_count.get(sym, 0),
            "earnings_date": earn.get(sym, {}).get("next") or earn.get(sym, {}).get("last"),
            "earnings_reported": bool(earn.get(sym, {}).get("last")) and not earn.get(sym, {}).get("next"),
            "catalyst": cat, "catalyst_note": cat_note,
        }

    pct = {k: rules.percentile_ranks({s: r.get(k) for s, r in rows.items()})
           for k in ("atr_pct", "intraday_share", "rel_volume", "news_count")}
    for sym, r in rows.items():
        r["score"] = round(
            WEIGHTS["atr_pct"] * pct["atr_pct"][sym]
            + WEIGHTS["intraday_share"] * pct["intraday_share"][sym]
            + WEIGHTS["rel_volume"] * pct["rel_volume"][sym]
            + WEIGHTS["news_count"] * pct["news_count"][sym]
            + WEIGHTS["catalyst"] * r["catalyst"], 4)
        bits = [f"moves {r['atr_pct']:.1f}% a day"]
        if r["intraday_share"] is not None:
            bits.append(f"{r['intraday_share'] * 100:.0f}% of it in-session")
        if r["rel_volume"] is not None:
            bits.append(f"volume {r['rel_volume']:.1f}x normal")
        if r["news_count"]:
            bits.append(f"{r['news_count']} headlines in 48h")
        if r["catalyst_note"]:
            bits.append(r["catalyst_note"])
        r["reason"] = ", ".join(bits)
    return sorted(rows.values(), key=lambda r: -r["score"])


async def _turnover(raw: FMPClient, symbols: list[str]) -> dict[str, float]:
    """price x volume from the batch quote (the previous/ongoing session)."""
    out: dict[str, float] = {}
    back = {market._fmp_symbol(s): s for s in symbols}
    for chunk in market._chunks(list(back)):
        data = await market._safe_get(raw, "/batch-quote", {"symbols": ",".join(chunk)})
        for r in data:
            sym = back.get(r.get("symbol"))
            if sym:
                out[sym] = float(r.get("price") or 0) * float(r.get("volume") or 0)
    return out


async def refresh(raw: Optional[FMPClient] = None) -> dict[str, Any]:
    """Re-rank and store today's watch list. Returns a short summary."""
    own = raw is None
    raw = raw or FMPClient()
    try:
        ranked = await rank(raw)
    finally:
        if own:
            await raw.aclose()
    if not ranked:
        store.log_event("universe", "ranking produced no stocks — keeping the previous list")
        return {"ok": False, "count": 0, "error": "no stocks passed the filters"}

    size = config.get("desk_universe_size")
    chosen = ranked[:size]
    have = {r["symbol"] for r in chosen}
    by_sym = {r["symbol"]: r for r in ranked}
    for t in store.open_trades():                     # never drop a held name
        if t["symbol"] not in have:
            row = dict(by_sym.get(t["symbol"]) or {"symbol": t["symbol"], "score": 0})
            row["reason"] = "kept: open paper trade. " + (row.get("reason") or "")
            chosen.append(row)
            have.add(t["symbol"])
    for i, r in enumerate(chosen, 1):
        r["rank"] = i
    as_of = datetime.now(rules.ET).strftime("%Y-%m-%d %H:%M")
    prev = {r["symbol"] for r in store.current_universe()}
    store.save_universe(as_of, chosen)
    added, dropped = sorted(have - prev), sorted(prev - have)
    store.set_state("universe", {"as_of": as_of, "count": len(chosen),
                                 "ranked_from": len(ranked),
                                 "added": added, "dropped": dropped})
    store.log_event("universe",
                    f"watch list refreshed: {len(chosen)} stocks from {len(ranked)} ranked"
                    + (f"; added {', '.join(added[:8])}" if added and prev else "")
                    + (f"; dropped {', '.join(dropped[:8])}" if dropped else ""))
    return {"ok": True, "as_of": as_of, "count": len(chosen),
            "ranked_from": len(ranked), "added": added, "dropped": dropped}
