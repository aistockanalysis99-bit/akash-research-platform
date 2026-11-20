"""Rolling daily research decisions, independent of executable order intents."""
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

from ..db.schema import get_connection
from ..simulator_engine import PointInTimeEngine
from ..strategy_v4_engine import StrategyV4Config, evaluate_strategy_v4_entry
from .alpaca import AlpacaPaperClient
from .strategy_v4_live import (
    MarketSessionContext, _frame_from_alpaca, _market_volatility,
    _previous_z, _rejection_details, load_elite_pairs, canonical_hash,
)


def connection():
    conn = get_connection()
    conn.execute("CREATE TABLE IF NOT EXISTS pair_analysis_cache "
                 "(session_date TEXT PRIMARY KEY, config_hash TEXT NOT NULL, payload_json TEXT NOT NULL)")
    return conn


def cached_history():
    conn = connection()
    try:
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT payload_json FROM pair_analysis_cache ORDER BY session_date DESC LIMIT 15")]
    finally:
        conn.close()


def refresh_history(broker=None):
    broker = broker or AlpacaPaperClient()
    config = StrategyV4Config.load()
    pairs = load_elite_pairs()
    fingerprint = canonical_hash({"config": vars(config), "pairs": pairs, "contract": 1})
    clock = broker.get_clock()
    today = datetime.fromisoformat(clock.timestamp.replace("Z", "+00:00")).date()
    calendar = sorted(str(r["date"])[:10] for r in broker.get_calendar(
        today - timedelta(days=65), today).items)
    sessions = calendar[-15:]
    if not sessions:
        return cached_history()
    conn = connection()
    try:
        existing = {r[0] for r in conn.execute(
            "SELECT session_date FROM pair_analysis_cache WHERE config_hash=?", (fingerprint,))}
    finally:
        conn.close()
    missing = [d for d in sessions if d not in existing]
    if not missing:
        return cached_history()
    cutoff = datetime.fromisoformat(calendar[-2]).date()
    now = datetime.now(timezone.utc)
    context = MarketSessionContext(now, today, cutoff, now, now, False)
    symbols = {p[k] for p in pairs for k in ("ticker_a", "ticker_b")}
    frame = _frame_from_alpaca(broker, symbols, context, config.lookback_days + 30)
    for session in missing:
        previous = [d for d in calendar if d < session]
        if not previous:
            continue
        data_date = previous[-1]
        sliced = frame.loc[:data_date]
        engine = PointInTimeEngine(df=sliced, pairs=pairs, default_lookback=config.lookback_days)
        signals = []
        for pair in pairs:
            ta, tb = pair["ticker_a"], pair["ticker_b"]
            setup = engine.calculate_pair_pit(ta, tb, data_date, lookback_days=config.lookback_days)
            payload = {"pair_name": f"{ta}/{tb}"}
            reason = "PAIR_DATA_UNAVAILABLE"
            if setup:
                entry = evaluate_strategy_v4_entry(setup, config,
                    previous_z=_previous_z(sliced, setup), market_vol_pct=_market_volatility(sliced),
                    earnings_blackout=False)
                failed = [k for k, passed in setup.checks.items()
                          if not passed and k != "z_score_divergence"]
                reason = "GAUNTLET_FAILED" if failed else (None if entry.accepted else entry.reason)
                payload.update(setup.to_dict())
                payload.update(z_score=setup.current_z_score, spread_vol_pct=setup.relative_spread_vol_pct,
                               failed_checks=failed, momentum_slope=entry.momentum_slope)
            signals.append({"ticker_a": ta, "ticker_b": tb,
                "decision": "REJECTED" if reason else "QUALIFIED",
                "rejection_reason": reason, "payload": payload,
                "rejection_details": _rejection_details(reason, payload, config) if reason else []})
        result = {"session_date": session, "data_cutoff_date": data_date,
                  "calculated_at": now.isoformat(), "analysis_type": "historical_research",
                  "qualification_scope": "Statistical entry rules. Historical earnings and broker eligibility were not evaluated.",
                  "signals": signals, "rejection_counts": dict(Counter(
                      s["rejection_reason"] for s in signals if s["rejection_reason"]))}
        conn = connection()
        try:
            conn.execute("INSERT INTO pair_analysis_cache VALUES (?,?,?) ON CONFLICT(session_date) "
                         "DO UPDATE SET config_hash=excluded.config_hash,payload_json=excluded.payload_json",
                         (session, fingerprint, json.dumps(result)))
            conn.execute("DELETE FROM pair_analysis_cache WHERE session_date NOT IN "
                         "(SELECT session_date FROM pair_analysis_cache ORDER BY session_date DESC LIMIT 15)")
            conn.commit()
        finally:
            conn.close()
    return cached_history()
