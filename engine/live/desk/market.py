"""Signal Desk market data — thin, defensive wrappers over FMP `/stable/`.

Every function takes an open `FMPClient` and returns plain dicts/lists. None of
them raise on missing data: an empty result simply means "no fill / no rank /
no context this cycle".

FMP facts this file relies on (verified against the live plan):
  * `/batch-quote`              last regular-session trade; `timestamp` in SECONDS
  * `/batch-aftermarket-quote`  live bid/ask incl. extended hours; `timestamp` in MS
  * `/news/stock`, `/news/press-releases`  `publishedDate` is US Eastern, naive
  * `/historical-chart/5min`    regular-session bars only, newest first
  * `/earnings-calendar`        no before/after-market flag; `epsActual` null
                                until the company has reported
"""
from __future__ import annotations

import hashlib
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional

from ...data.fmp_client import FMPClient
from .rules import ET, session

log = logging.getLogger(__name__)

# A quote older than this is not tradable (market shut, halted, or feed stale).
FRESH_SECS = 300
# When only a last-trade price is available (no live book), assume this much
# each side of it so paper fills are never better than a real one would be.
ASSUMED_HALF_SPREAD_PCT = 0.03
CLOCK_SKEW_SECS = 10
_CHUNK = 50


def _chunks(xs: list[str], n: int = _CHUNK):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def _fmp_symbol(sym: str) -> str:
    return sym.replace(".", "-")          # BRK.B -> BRK-B on FMP


async def _get_or_none(raw: FMPClient, path: str, params: dict) -> Optional[list]:
    """Rows, or None when the CALL failed (so callers can tell "no data" from
    "could not ask")."""
    try:
        data = await raw._get(path, params)
        return data if isinstance(data, list) else []
    except Exception as e:  # noqa: BLE001 — never a crash
        log.warning("desk.market: %s failed: %s", path, str(e)[:160])
        return None


async def _safe_get(raw: FMPClient, path: str, params: dict) -> list:
    return (await _get_or_none(raw, path, params)) or []


# --------------------------------------------------------------------------- #
# Quotes
# --------------------------------------------------------------------------- #

async def quotes(raw: FMPClient, symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Best available quote per symbol.

    Each value: {bid, ask, mid, last, prev_close, change_pct, age_s, source,
    fresh}. `source` is "book" (a live bid/ask) or "last" (last trade with an
    assumed spread). `fresh` False means: do NOT fill against this quote.
    """
    out: dict[str, dict[str, Any]] = {}
    if not symbols:
        return out
    now = time.time()
    in_regular = session(datetime.now(ET)) == "regular"
    back = {_fmp_symbol(s): s for s in symbols}
    for chunk in _chunks(list(back)):
        joined = ",".join(chunk)
        reg = await _safe_get(raw, "/batch-quote", {"symbols": joined})
        ext = await _get_or_none(raw, "/batch-aftermarket-quote", {"symbols": joined})
        ext_by = {r.get("symbol"): r for r in (ext or [])}
        for r in reg:
            fsym = r.get("symbol")
            sym = back.get(fsym)
            if not sym:
                continue
            last = float(r.get("price") or 0)
            last_age = now - float(r.get("timestamp") or 0)
            q: dict[str, Any] = {
                "last": last,
                "prev_close": float(r.get("previousClose") or 0) or None,
                "change_pct": r.get("changePercentage"),
                "bid": None, "ask": None, "mid": last or None,
                "age_s": round(last_age), "source": "last", "fresh": False,
                "fetched_at": now,
            }
            e = ext_by.get(fsym) or {}
            bid, ask = float(e.get("bidPrice") or 0), float(e.get("askPrice") or 0)
            book_age = now - float(e.get("timestamp") or 0) / 1000.0
            if bid > 0 and ask >= bid and _age_ok(book_age):
                q.update(bid=bid, ask=ask, mid=(bid + ask) / 2,
                         age_s=round(book_age), source="book", fresh=True)
            elif in_regular and ext is not None and last > 0 and _age_ok(last_age):
                # Last-trade fallback ONLY in the regular session, and only when
                # the live-book call itself worked. Outside regular hours the
                # last regular print says nothing about where the stock trades
                # now, so using it would hand out impossible fills.
                half = last * ASSUMED_HALF_SPREAD_PCT / 100.0
                q.update(bid=last - half, ask=last + half, mid=last, fresh=True)
            out[sym] = q
    return out


def _age_ok(age_s: float) -> bool:
    """Fresh, and not from the future by more than a small clock skew (a wrong
    timestamp unit or a bad host clock must never pass as 'fresh')."""
    return -CLOCK_SKEW_SECS <= age_s <= FRESH_SECS


def still_fresh(quote: Optional[dict[str, Any]]) -> bool:
    """True if a quote fetched earlier is STILL usable for a fill right now."""
    if not quote or not quote.get("fresh"):
        return False
    held = time.time() - float(quote.get("fetched_at") or 0)
    return _age_ok(float(quote.get("age_s") or 0) + held)


# --------------------------------------------------------------------------- #
# Bars
# --------------------------------------------------------------------------- #

async def daily_bars(raw: FMPClient, symbol: str, days: int = 110) -> list[dict]:
    """Daily OHLCV, oldest first (unadjusted — fine for short-window ATR)."""
    today = datetime.now(ET).date()
    data = await _safe_get(raw, "/historical-price-eod/full", {
        "symbol": _fmp_symbol(symbol),
        "from": (today - timedelta(days=days)).isoformat(),
        "to": today.isoformat(),
    })
    bars = [b for b in data if b.get("close") and b.get("high") and b.get("low")]
    bars.sort(key=lambda b: b["date"])
    return bars


async def ref_price_before(raw: FMPClient, symbol: str, published_et: str,
                           fallback: Optional[float]) -> Optional[float]:
    """The price the stock was at just before a news item hit.

    Uses the last regular-session 5-minute bar that closed at or before the
    publish time. News outside regular hours therefore references the last
    regular close, so any extended-hours reaction counts as "already moved".
    """
    try:
        pub = datetime.strptime(published_et[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return fallback
    data = await _safe_get(raw, "/historical-chart/5min", {
        "symbol": _fmp_symbol(symbol),
        "from": (pub.date() - timedelta(days=5)).isoformat(),
        "to": pub.date().isoformat(),
    })
    best: Optional[tuple[datetime, float]] = None
    for b in data:
        try:
            # bar timestamp is its START; it has closed 5 minutes later
            closed = datetime.strptime(b["date"][:19], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=5)
        except (KeyError, TypeError, ValueError):
            continue
        if closed <= pub and (best is None or closed > best[0]):
            best = (closed, float(b["close"]))
    return best[1] if best else fallback


# --------------------------------------------------------------------------- #
# News
# --------------------------------------------------------------------------- #

def _news_item(r: dict, kind: str, wanted: dict[str, str]) -> Optional[dict[str, Any]]:
    sym = wanted.get(str(r.get("symbol") or "").upper())
    title = (r.get("title") or "").strip()
    published = (r.get("publishedDate") or "")[:19]
    if not sym or not title or not published:
        return None
    url = (r.get("url") or "").strip()
    if not url:
        digest = hashlib.sha1(f"{sym}|{published}|{title}".encode()).hexdigest()[:20]
        url = f"fmp:{kind}:{digest}"
    return {
        "url": url, "symbol": sym, "published_et": published,
        "source": r.get("publisher") or r.get("site") or "",
        "title": title[:300], "snippet": (r.get("text") or "").strip()[:1200],
        "kind": kind,
    }


async def fetch_news(raw: FMPClient, symbols: list[str]) -> list[dict[str, Any]]:
    """Latest articles + press releases for the symbols, newest first."""
    items: list[dict[str, Any]] = []
    if not symbols:
        return items
    wanted = {_fmp_symbol(s).upper(): s for s in symbols}
    today = datetime.now(ET).date()
    frm = (today - timedelta(days=1)).isoformat()
    for chunk in _chunks(list(wanted), 40):
        joined = ",".join(chunk)
        for path, kind in (("/news/stock", "news"), ("/news/press-releases", "press")):
            data = await _safe_get(raw, path, {
                "symbols": joined, "from": frm, "to": today.isoformat(),
                "limit": 250, "page": 0,
            })
            for r in data:
                it = _news_item(r, kind, wanted)
                if it:
                    items.append(it)
    items.sort(key=lambda x: x["published_et"], reverse=True)
    return items


# --------------------------------------------------------------------------- #
# Earnings
# --------------------------------------------------------------------------- #

async def earnings_calendar_map(raw: FMPClient, symbols: list[str],
                                back_days: int = 7, fwd_days: int = 14) -> dict[str, dict[str, Any]]:
    """Cheap one-call version from the all-market calendar. RANKING ONLY — a
    failed or truncated calendar just means a missing catalyst bonus. Trading
    decisions use `earnings_map`, which asks per symbol and reports failures.
    """
    want = {_fmp_symbol(s).upper(): s for s in symbols}
    today = datetime.now(ET).date()
    data = await _safe_get(raw, "/earnings-calendar", {
        "from": (today - timedelta(days=back_days)).isoformat(),
        "to": (today + timedelta(days=fwd_days)).isoformat(),
    })
    out: dict[str, dict[str, Any]] = {s: {"next": None, "last": None} for s in symbols}
    for r in data:
        sym = want.get(str(r.get("symbol") or "").upper())
        d = r.get("date")
        if sym and d:
            _fold_earnings(out[sym], d, r.get("epsActual") is not None, today)
    return out


def _fold_earnings(slot: dict[str, Any], d: str, reported: bool, today: date) -> None:
    if reported:
        if slot["last"] is None or d > slot["last"]:
            slot["last"] = d
    elif d >= today.isoformat():
        if slot["next"] is None or d < slot["next"]:
            slot["next"] = d


async def earnings_map(raw: FMPClient, symbols: list[str]
                       ) -> dict[str, Optional[dict[str, Any]]]:
    """Per symbol: next unreported earnings date and last reported one.

    {sym: {"next": "YYYY-MM-DD"|None, "last": "YYYY-MM-DD"|None}}, or
    {sym: None} when that symbol's lookup FAILED — "unknown" must never be
    read as "no earnings coming".
    """
    today = datetime.now(ET).date()
    floor = (today - timedelta(days=10)).isoformat()

    async def one(sym: str) -> tuple[str, Optional[dict[str, Any]]]:
        data = await _get_or_none(raw, "/earnings", {"symbol": _fmp_symbol(sym), "limit": 6})
        if data is None:
            return sym, None
        slot: dict[str, Any] = {"next": None, "last": None}
        for r in data:
            d = r.get("date")
            if d and d >= floor:
                _fold_earnings(slot, d, r.get("epsActual") is not None, today)
        return sym, slot

    import asyncio
    return dict(await asyncio.gather(*[one(s) for s in dict.fromkeys(symbols)]))


def earnings_blackout(next_date: Optional[str], today: Optional[date] = None) -> bool:
    """True when an unreported earnings print is today or the next weekday.

    Earnings moves arrive as a gap while the market is shut — exactly the move
    the desk cannot catch — so no new entry is taken into one.
    """
    if not next_date:
        return False
    today = today or datetime.now(ET).date()
    try:
        d = date.fromisoformat(next_date)
    except ValueError:
        return False
    if d < today:
        return False
    nxt = today + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return d <= nxt
