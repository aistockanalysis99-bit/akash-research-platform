"""Signal Desk live results — the scorecard that decides whether it goes live.

Everything is computed from closed paper trades (realized results only);
open trades are shown separately as unrealized.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from . import config, rules, store

# The bar the paper record must clear before real money is considered. Fixed
# up front so the result is judged honestly, not after the fact.
GATE = {
    "min_trades": 40,
    "min_expectancy_r": 0.15,
    "min_profit_factor": 1.3,
    "max_drawdown_pct": 10.0,
}


def _bucket(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if not n:
        return {"trades": 0}
    pnls = [float(t.get("pnl_usd") or 0) for t in trades]
    rs = [float(t.get("r_multiple") or 0) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    return {
        "trades": n,
        "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / n * 100, 1),
        "total_pnl": round(sum(pnls), 2),
        "avg_win": round(gross_win / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "expectancy_r": round(sum(rs) / n, 3),
        "profit_factor": (round(gross_win / gross_loss, 2) if gross_loss > 0
                          else None),
        "best_r": round(max(rs), 2), "worst_r": round(min(rs), 2),
    }


def _utc(stamp: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.strptime(stamp or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _hold_days(t: dict[str, Any]) -> Optional[float]:
    a, b = _utc(t.get("entry_at")), _utc(t.get("exit_at"))
    return (b - a).total_seconds() / 86400.0 if a and b else None


def _same_et_day(t: dict[str, Any]) -> bool:
    """Opened and closed on the same US-Eastern calendar day."""
    b = _utc(t.get("exit_at"))
    return bool(b and b.astimezone(rules.ET).date().isoformat() == str(t.get("entry_day")))


def equity_curve(closed: list[dict[str, Any]], start: float) -> list[dict[str, Any]]:
    """Realized equity after each closed trade, oldest first."""
    pts = [{"t": None, "equity": round(start, 2), "trade": None}]
    eq = start
    for t in closed:
        eq += float(t.get("pnl_usd") or 0)
        pts.append({"t": t.get("exit_at"), "equity": round(eq, 2),
                    "trade": f"{t['symbol']} {'L' if t['side'] > 0 else 'S'}"})
    return pts


def max_drawdown_pct(curve: list[dict[str, Any]]) -> float:
    peak, worst = None, 0.0
    for p in curve:
        e = p["equity"]
        peak = e if peak is None or e > peak else peak
        if peak and peak > 0:
            worst = max(worst, (peak - e) / peak * 100.0)
    return round(worst, 2)


def summary() -> dict[str, Any]:
    # Frozen at the first trade, so editing the setting later cannot rewrite
    # the history of the curve.
    start = float(store.get_state("start_capital") or config.get("desk_paper_capital"))
    closed = store.all_closed_chronological()
    open_now = store.open_trades()
    curve = equity_curve(closed, start)
    overall = _bucket(closed)

    unreal = 0.0
    for t in open_now:
        if t.get("last_price"):
            unreal += rules.pnl_usd(int(t["side"]), float(t["entry_price"]),
                                    float(t["last_price"]), int(t["qty"]))
    # Drawdown counts open losers too: a book sitting on unrealized losses must
    # not look healthier than it is to the go-live gate.
    marked = curve + [{"t": None, "equity": curve[-1]["equity"] + min(unreal, 0.0), "trade": None}]
    dd = max_drawdown_pct(marked)
    holds = [h for h in (_hold_days(t) for t in closed) if h is not None]
    same_day = sum(1 for t in closed if _same_et_day(t))

    grouped: dict[str, list[dict[str, Any]]] = {}
    for t in closed:
        grouped.setdefault(t.get("exit_reason") or "unknown", []).append(t)
    by_reason = {k: _bucket(v) for k, v in grouped.items()}

    n = overall.get("trades", 0)
    checks = [
        {"name": f"At least {GATE['min_trades']} closed trades",
         "value": n, "pass": n >= GATE["min_trades"]},
        {"name": f"Average result at least +{GATE['min_expectancy_r']}R per trade",
         "value": overall.get("expectancy_r"),
         "pass": n > 0 and (overall.get("expectancy_r") or 0) >= GATE["min_expectancy_r"]},
        {"name": f"Profit factor at least {GATE['min_profit_factor']}",
         "value": overall.get("profit_factor"),
         # no losing trade at all = an unbounded profit factor, which passes
         "pass": n > 0 and (
             (overall.get("profit_factor") or 0) >= GATE["min_profit_factor"]
             or (overall.get("losses") == 0 and (overall.get("wins") or 0) > 0))},
        {"name": f"Worst drawdown no more than {GATE['max_drawdown_pct']}%",
         "value": dd, "pass": n > 0 and dd <= GATE["max_drawdown_pct"]},
    ]
    realized = overall.get("total_pnl", 0.0) if n else 0.0
    return {
        "start_capital": start,
        "equity": round(start + realized, 2),
        "realized_pnl": round(realized, 2),
        "unrealized_pnl": round(unreal, 2),
        "return_pct": round(realized / start * 100, 2) if start else 0.0,
        "max_drawdown_pct": dd,
        "overall": overall,
        "long": _bucket([t for t in closed if t["side"] > 0]),
        "short": _bucket([t for t in closed if t["side"] < 0]),
        "by_exit_reason": by_reason,
        "avg_hold_days": round(sum(holds) / len(holds), 2) if holds else None,
        "same_day_exits": same_day,
        "open_trades": len(open_now),
        "first_trade_at": closed[0]["entry_at"] if closed else None,
        "equity_curve": curve,
        "go_live_gate": {"ready": all(c["pass"] for c in checks), "checks": checks},
    }
