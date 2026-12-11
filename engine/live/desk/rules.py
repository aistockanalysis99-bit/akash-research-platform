"""Signal Desk rules — pure functions, no I/O, fully unit-testable.

Conventions
-----------
side        +1 = long, -1 = short
R           the initial stop distance in dollars per share (risk unit)
bars        list of dicts {date, open, high, low, close, volume}, oldest first
quote       dict {bid, ask, mid}

Fill honesty: a long buys at the ASK and sells at the BID; a short sells at the
BID and covers at the ASK. A stop TRIGGERS only when the far side of the book
has crossed it and a target only when the exit side has reached it (so a thin
overnight quote can fake neither), and both FILL on the real exit side — if
price has gapped through the stop, the fill is the worse, real price.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

LONG, SHORT = 1, -1


# --------------------------------------------------------------------------- #
# Volatility / "is the move catchable" maths
# --------------------------------------------------------------------------- #

def atr(bars: list[dict], n: int = 14) -> Optional[float]:
    """Average true range over the last `n` bars (simple mean of true range)."""
    if len(bars) < n + 1:
        return None
    trs: list[float] = []
    for prev, cur in zip(bars[-(n + 1):-1], bars[-n:]):
        h, l, pc = float(cur["high"]), float(cur["low"]), float(prev["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs) if trs else None


def intraday_share(bars: list[dict], n: int = 20) -> Optional[float]:
    """Share of a stock's daily movement that happens while the market is OPEN.

    For each day: gap = |open - previous close| (move you cannot trade in a
    regular session), body = |close - open| (move you can). Returns
    sum(body) / (sum(body) + sum(gap)) in [0, 1]. Near 1 = moves are catchable;
    near 0 = the stock mostly gaps and then sits still.
    """
    if len(bars) < n + 1:
        return None
    gap = body = 0.0
    for prev, cur in zip(bars[-(n + 1):-1], bars[-n:]):
        gap += abs(float(cur["open"]) - float(prev["close"]))
        body += abs(float(cur["close"]) - float(cur["open"]))
    total = gap + body
    return body / total if total > 0 else None


def rel_volume(bars: list[dict], short: int = 5, long: int = 60) -> Optional[float]:
    """Recent average volume relative to the longer average (>1 = heating up)."""
    if len(bars) < short + 5:
        return None
    vols = [float(b.get("volume") or 0) for b in bars]
    recent = vols[-short:]
    base = vols[-long:] if len(vols) >= long else vols
    b = sum(base) / len(base) if base else 0.0
    return (sum(recent) / len(recent)) / b if b > 0 else None


def avg_dollar_volume(bars: list[dict], n: int = 20) -> Optional[float]:
    tail = bars[-n:]
    if not tail:
        return None
    return sum(float(b["close"]) * float(b.get("volume") or 0) for b in tail) / len(tail)


def percentile_ranks(values: dict[str, Optional[float]]) -> dict[str, float]:
    """Map each key to its percentile rank in [0, 1]. Missing values rank 0."""
    present = sorted((v, k) for k, v in values.items() if v is not None)
    n = len(present)
    out = {k: 0.0 for k in values}
    if n == 1:
        out[present[0][1]] = 1.0
        return out
    i = 0
    while i < n:
        j = i
        while j + 1 < n and present[j + 1][0] == present[i][0]:
            j += 1
        rank = ((i + j) / 2) / (n - 1)          # ties share the average rank
        for t in range(i, j + 1):
            out[present[t][1]] = rank
        i = j + 1
    return out


# --------------------------------------------------------------------------- #
# Trade planning
# --------------------------------------------------------------------------- #

def chase_check(side: int, ref_price: float, now_price: float, atr_value: float,
                chase_max_atr: float) -> tuple[bool, float]:
    """Has price already run too far in the signal's direction since the news?

    Returns (ok, moved_atr) where moved_atr is the move since `ref_price`
    measured in ATRs, positive when it went the signal's way.
    """
    if atr_value <= 0 or ref_price <= 0:
        return False, 0.0
    moved = side * (now_price - ref_price) / atr_value
    return moved <= chase_max_atr, moved


def plan_trade(side: int, entry: float, atr_value: float,
               expected_move_pct: Optional[float], *, stop_atr: float,
               target_atr: float, min_reward_risk: float) -> dict[str, Any]:
    """Turn a direction + entry price into stop and target, or a rejection.

    The stop is always `stop_atr` ATRs away (that distance is 1R). The target
    is `target_atr` ATRs, but never further than the move the analysis itself
    expects — a target beyond the expected move would rarely be reached. If
    what is left gives less than `min_reward_risk`, the trade is not taken.
    """
    if entry <= 0 or atr_value <= 0:
        return {"ok": False, "reason": "no price or volatility data"}
    stop_dist = stop_atr * atr_value
    target_dist = target_atr * atr_value
    capped = False
    if expected_move_pct is not None and expected_move_pct > 0:
        exp_dist = entry * expected_move_pct / 100.0
        if exp_dist < target_dist:
            target_dist, capped = exp_dist, True
    rr = target_dist / stop_dist if stop_dist > 0 else 0.0
    if rr < min_reward_risk:
        return {"ok": False,
                "reason": (f"reward too small: expected move gives {rr:.2f}:1, "
                           f"need {min_reward_risk:.2f}:1")}
    stop = entry - side * stop_dist
    target = entry + side * target_dist
    if stop <= 0:
        return {"ok": False, "reason": "stop would be at or below zero"}
    return {"ok": True, "stop": round(stop, 4), "target": round(target, 4),
            "stop_dist": round(stop_dist, 4), "target_dist": round(target_dist, 4),
            "reward_risk": round(rr, 2), "target_capped_by_expected_move": capped}


def size_position(equity: float, entry: float, stop_dist: float, *,
                  risk_pct: float, max_position_pct: float) -> int:
    """Shares such that a stop-out loses `risk_pct` of equity, capped by size."""
    if equity <= 0 or entry <= 0 or stop_dist <= 0:
        return 0
    by_risk = (equity * risk_pct / 100.0) / stop_dist
    by_size = (equity * max_position_pct / 100.0) / entry
    return max(0, int(min(by_risk, by_size)))


def entry_fill(side: int, quote: dict) -> float:
    return float(quote["ask"]) if side == LONG else float(quote["bid"])


def exit_fill(side: int, quote: dict) -> float:
    return float(quote["bid"]) if side == LONG else float(quote["ask"])


def spread_pct(quote: dict) -> Optional[float]:
    bid, ask = float(quote.get("bid") or 0), float(quote.get("ask") or 0)
    if bid <= 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2
    return (ask - bid) / mid * 100.0


def r_multiple(side: int, entry: float, price: float, init_stop_dist: float) -> float:
    if init_stop_dist <= 0:
        return 0.0
    return side * (price - entry) / init_stop_dist


def pnl_usd(side: int, entry: float, exit_price: float, qty: int) -> float:
    return side * (exit_price - entry) * qty


# --------------------------------------------------------------------------- #
# Calendar helpers
# --------------------------------------------------------------------------- #

def now_et() -> datetime:
    return datetime.now(ET)


def add_trading_days(d: date, n: int) -> date:
    """`n` weekdays after `d` (market holidays are ignored — close enough for a
    max-hold deadline, and erring a day long is harmless)."""
    out = d
    left = max(0, n)
    while left > 0:
        out += timedelta(days=1)
        if out.weekday() < 5:
            left -= 1
    return out


def session(ts_et: datetime) -> str:
    """Which US equity session a moment falls in.

    regular 09:30-16:00, pre 04:00-09:30, post 16:00-20:00, overnight 20:00-04:00
    (Sun 20:00 to Fri 20:00), otherwise weekend. Holidays are not modelled here:
    the engine also requires a FRESH quote before any fill, which covers them.
    """
    wd, t = ts_et.weekday(), ts_et.time()
    if wd == 5 or (wd == 6 and t < time(20, 0)) or (wd == 4 and t >= time(20, 0)):
        return "weekend"
    if wd < 5 and time(9, 30) <= t < time(16, 0):
        return "regular"
    if wd < 5 and time(4, 0) <= t < time(9, 30):
        return "pre"
    if wd < 5 and time(16, 0) <= t < time(20, 0):
        return "post"
    return "overnight"


# --------------------------------------------------------------------------- #
# Exit decision
# --------------------------------------------------------------------------- #

def evaluate_exit(trade: dict, quote: dict, ts_et: datetime, *,
                  breakeven_r: float, quick_profit_r: float, eod_profit_r: float,
                  max_exit_spread_pct: float, earnings_exit: bool = False,
                  exit_requested: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Decide what to do with one open trade given a fresh quote.

    Returns one of:
        {"action": "exit", "reason": <str>, "price": <fill>}
        {"action": "move_stop", "stop": <new stop>}
        None  (hold)

    trade needs: side, entry_price, stop_price, target_price, init_stop_dist,
                 entry_day (ET date iso), deadline (ET date iso), breakeven_done

    Two protections against thin (overnight / pre-market) books:
      * Stops and targets trigger on the side of the book a real order would
        need. A long's stop fires only once even the ASK is at or below the
        stop (the whole market has moved there), and its target only once the
        BID reaches it (you could really sell there). One stray wide quote
        cannot fake either. The fill is still the real, possibly gapped, price.
      * Every other exit is a choice, not a trigger, so it waits for a book no
        wider than `max_exit_spread_pct` — nobody dumps a position into a 5%
        pre-market spread just because a deadline passed.
    """
    side = int(trade["side"])
    entry = float(trade["entry_price"])
    stop = float(trade["stop_price"])
    target = float(trade["target_price"])
    r_unit = float(trade["init_stop_dist"])
    bid, ask = float(quote["bid"]), float(quote["ask"])
    mid = (bid + ask) / 2
    out_px = exit_fill(side, quote)                 # what we would really get
    far_px = ask if side == LONG else bid           # the side that must cross a stop
    r_real = r_multiple(side, entry, out_px, r_unit)
    today = ts_et.date().isoformat()
    on_entry_day = today == str(trade.get("entry_day"))

    # 1. Stop — fills at the real (possibly gapped) price.
    if side * (far_px - stop) <= 0:
        reason = "breakeven_stop" if trade.get("breakeven_done") else "stop"
        return {"action": "exit", "reason": reason, "price": out_px}
    # 2. Target — only when the exit side itself has reached it.
    if side * (out_px - target) >= 0:
        return {"action": "exit", "reason": "target", "price": out_px}

    sp = spread_pct(quote)
    orderly = sp is not None and sp <= max_exit_spread_pct
    if orderly:
        # 3. Requested / forced exits.
        if exit_requested:
            return {"action": "exit", "reason": exit_requested, "price": out_px}
        if earnings_exit:
            return {"action": "exit", "reason": "pre_earnings", "price": out_px}
        if today > str(trade.get("deadline") or "9999-12-31"):
            return {"action": "exit", "reason": "time_limit", "price": out_px}
        # 4. Same-day profit taking.
        if on_entry_day and r_real >= quick_profit_r:
            return {"action": "exit", "reason": "quick_profit", "price": out_px}
        if (on_entry_day and r_real >= eod_profit_r
                and time(15, 50) <= ts_et.time() < time(16, 0) and ts_et.weekday() < 5):
            return {"action": "exit", "reason": "day_end_profit", "price": out_px}
        # 5. Protect a winner: stop to entry once it has earned `breakeven_r`.
        if not trade.get("breakeven_done") and r_multiple(side, entry, mid, r_unit) >= breakeven_r:
            return {"action": "move_stop", "stop": round(entry, 4)}
    return None
