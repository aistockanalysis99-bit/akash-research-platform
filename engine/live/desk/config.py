"""Signal Desk rule parameters.

Stored in the shared `settings` table under `desk_*` keys so they survive
restarts and can be edited from the UI. Every value is clamped to a sane
range on read, so a bad edit can never produce a nonsensical rule.
"""
from __future__ import annotations

from typing import Any

from .. import settings as live_settings

# key -> (default, kind, lo, hi, plain-English description)
SPEC: dict[str, tuple[Any, str, Any, Any, str]] = {
    "desk_enabled":            (True,  "bool", None, None, "Master switch for the 24/7 desk"),
    # ---- universe -------------------------------------------------------- #
    "desk_universe_size":      (25,    "int",  5, 40,  "How many stocks the desk watches"),
    "desk_min_price":          (10.0,  "float", 1, 500, "Minimum share price to be watched"),
    "desk_min_dollar_vol_m":   (300.0, "float", 10, 20000, "Minimum average daily $ volume (millions)"),
    # ---- signal gate ----------------------------------------------------- #
    "desk_min_conviction":     (7,     "int",  1, 10,  "Minimum AI conviction to open a trade"),
    "desk_max_signals_per_day": (3,    "int",  1, 10,  "Cap on new trades per day (a cap, not a target)"),
    "desk_max_open":           (6,     "int",  1, 20,  "Maximum open paper trades at once"),
    "desk_allow_short":        (True,  "bool", None, None, "Allow short signals"),
    "desk_chase_max_atr":      (0.75,  "float", 0.1, 3.0, "Skip if price already ran this many ATRs since the news"),
    "desk_max_spread_pct":     (0.40,  "float", 0.02, 3.0, "Skip entry if bid/ask spread is wider than this (%)"),
    "desk_pending_minutes":    (90,    "int",  5, 720, "How long a signal waits for a fair quote before expiring"),
    # ---- exits ----------------------------------------------------------- #
    "desk_stop_atr":           (1.0,   "float", 0.3, 4.0, "Stop distance in ATRs (this is 1R)"),
    "desk_target_atr":         (2.0,   "float", 0.5, 8.0, "Target distance in ATRs"),
    "desk_min_reward_risk":    (1.5,   "float", 0.5, 5.0, "Minimum reward:risk for a trade to be taken"),
    "desk_breakeven_r":        (1.0,   "float", 0.3, 5.0, "Move the stop to entry once profit reaches this many R"),
    "desk_quick_profit_r":     (1.5,   "float", 0.3, 5.0, "On entry day, take profit immediately at this many R"),
    "desk_eod_profit_r":       (1.0,   "float", 0.2, 5.0, "On entry day, take profit at the close if at least this many R"),
    "desk_max_hold_days":      (10,    "int",  1, 30,  "Maximum trading days a trade is held"),
    "desk_max_exit_spread_pct": (1.0,  "float", 0.05, 10.0, "Planned exits wait while the bid/ask spread is wider than this (%)"),
    # ---- paper book ------------------------------------------------------ #
    "desk_paper_capital":      (100000.0, "float", 1000, 100000000, "Paper account starting capital ($)"),
    "desk_risk_pct":           (1.0,   "float", 0.1, 5.0, "Paper capital risked per trade (%)"),
    "desk_max_position_pct":   (20.0,  "float", 1, 100, "Largest single position as % of paper capital"),
    # ---- notifications --------------------------------------------------- #
    "desk_telegram":           (False, "bool", None, None, "Send desk signals and exits to Telegram"),
    "desk_telegram_chat_id":   ("",    "str",  None, None, "Telegram chat for desk messages (blank = main chat)"),
    "desk_telegram_use_topic": (False, "bool", None, None, "Post desk messages in their own topic (group must have Topics on)"),
    "desk_telegram_topic_name": ("Signal Desk", "str", None, None, "Name of the desk's Telegram topic (used when it is created)"),
}


def get(key: str) -> Any:
    default, kind, lo, hi, _ = SPEC[key]
    if kind == "bool":
        return live_settings._get_bool(key, default)
    if kind == "int":
        return live_settings._get_int(key, default, lo, hi)
    if kind == "float":
        return live_settings._get_float(key, default, lo, hi)
    raw = live_settings._get_raw(key)
    return default if raw is None else raw.strip()


def get_all() -> dict[str, dict[str, Any]]:
    return {
        k: {"value": get(k), "default": spec[0], "kind": spec[1],
            "min": spec[2], "max": spec[3], "label": spec[4]}
        for k, spec in SPEC.items()
    }


def update(changes: dict[str, Any]) -> dict[str, Any]:
    """Apply edits. Unknown keys and out-of-range values are rejected."""
    applied: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key, value in (changes or {}).items():
        if key not in SPEC:
            errors[key] = "unknown setting"
            continue
        _, kind, lo, hi, _ = SPEC[key]
        try:
            if kind == "bool":
                v = value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
                live_settings._set_raw(key, "true" if v else "false")
            elif kind == "int":
                v = int(value)
                if not (lo <= v <= hi):
                    raise ValueError(f"must be between {lo} and {hi}")
                live_settings._set_raw(key, str(v))
            elif kind == "float":
                v = float(value)
                if not (lo <= v <= hi):
                    raise ValueError(f"must be between {lo} and {hi}")
                live_settings._set_raw(key, str(v))
            else:
                v = str(value).strip()
                live_settings._set_raw(key, v)
            applied[key] = v
        except (TypeError, ValueError) as e:
            errors[key] = str(e)[:120]
    return {"applied": applied, "errors": errors}
