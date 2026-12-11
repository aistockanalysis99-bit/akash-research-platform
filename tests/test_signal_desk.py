"""Signal Desk — rule maths and paper-book behaviour.

Every expected number below is worked out by hand in the comment beside it.
The engine tests run against a throw-away SQLite file and stub out market
data and the model, so nothing here touches the network.
"""
from __future__ import annotations

import asyncio
import time
from datetime import date, datetime

import pytest

from engine.live.desk import rules
from engine.live.desk.rules import ET, LONG, SHORT


def _bars(rows):
    """rows: (open, high, low, close[, volume])"""
    return [{"date": f"2026-01-{i + 1:02d}", "open": r[0], "high": r[1], "low": r[2],
             "close": r[3], "volume": (r[4] if len(r) > 4 else 1000)}
            for i, r in enumerate(rows)]


# --------------------------------------------------------------------------- #
# Volatility maths
# --------------------------------------------------------------------------- #

def test_atr_uses_true_range_including_gaps():
    # prev close 100. Day1: H104 L101 -> TR = max(3, |104-100|, |101-100|) = 4
    # Day2 (prev close 103): H103 L99 -> TR = max(4, 0, 4) = 4
    # Day3 (prev close 100): H108 L106 -> gap up, TR = max(2, 8, 6) = 8
    bars = _bars([(100, 100, 100, 100), (101, 104, 101, 103),
                  (103, 103, 99, 100), (106, 108, 106, 107)])
    assert rules.atr(bars, n=3) == pytest.approx((4 + 4 + 8) / 3)
    assert rules.atr(bars, n=4) is None          # needs n+1 bars


def test_intraday_share_separates_gap_from_session_move():
    # Day1: gap |102-100| = 2, body |105-102| = 3
    # Day2: gap |105-105| = 0, body |100-105| = 5
    # share = (3+5) / (3+5 + 2+0) = 0.8
    bars = _bars([(100, 100, 100, 100), (102, 105, 102, 105), (105, 105, 100, 100)])
    assert rules.intraday_share(bars, n=2) == pytest.approx(0.8)
    # A pure gapper: opens +10 then goes nowhere -> share 0
    gapper = _bars([(100, 100, 100, 100), (110, 110, 110, 110), (120, 120, 120, 120)])
    assert rules.intraday_share(gapper, n=2) == 0.0


def test_rel_volume_and_dollar_volume():
    bars = _bars([(10, 10, 10, 10, 100)] * 10 + [(10, 10, 10, 10, 300)] * 5)
    # recent 5 avg = 300; base (all 15) avg = (1000 + 1500)/15 = 166.67 -> 1.8
    assert rules.rel_volume(bars, short=5, long=60) == pytest.approx(1.8)
    assert rules.avg_dollar_volume(bars, n=5) == pytest.approx(3000)


def test_percentile_ranks_handle_ties_and_missing():
    r = rules.percentile_ranks({"A": 1.0, "B": 2.0, "C": 2.0, "D": 3.0, "E": None})
    assert r["A"] == 0.0 and r["D"] == 1.0
    assert r["B"] == r["C"] == pytest.approx(0.5)     # tie shares (1+2)/2 / 3
    assert r["E"] == 0.0


# --------------------------------------------------------------------------- #
# Trade planning
# --------------------------------------------------------------------------- #

def test_plan_long_and_short_are_mirror_images():
    kw = dict(stop_atr=1.0, target_atr=2.0, min_reward_risk=1.5)
    long = rules.plan_trade(LONG, 100.0, 2.0, None, **kw)
    assert long["ok"] and long["stop"] == 98.0 and long["target"] == 104.0
    assert long["reward_risk"] == 2.0
    short = rules.plan_trade(SHORT, 100.0, 2.0, None, **kw)
    assert short["ok"] and short["stop"] == 102.0 and short["target"] == 96.0


def test_plan_target_is_capped_by_the_expected_move():
    kw = dict(stop_atr=1.0, target_atr=2.0, min_reward_risk=1.5)
    # expects 3.5% more from 100 = $3.50 < 2 ATR ($4) -> target 103.5, RR 1.75
    p = rules.plan_trade(LONG, 100.0, 2.0, 3.5, **kw)
    assert p["ok"] and p["target"] == 103.5 and p["reward_risk"] == 1.75
    assert p["target_capped_by_expected_move"] is True
    # expects only 2% = $2 -> RR 1.0 < 1.5 -> not taken
    p = rules.plan_trade(LONG, 100.0, 2.0, 2.0, **kw)
    assert not p["ok"] and "reward too small" in p["reason"]


def test_plan_rejects_missing_data():
    kw = dict(stop_atr=1.0, target_atr=2.0, min_reward_risk=1.5)
    assert not rules.plan_trade(LONG, 0, 2.0, None, **kw)["ok"]
    assert not rules.plan_trade(LONG, 100, 0, None, **kw)["ok"]


def test_size_position_by_risk_then_capped_by_size():
    # $100k, 1% risk = $1,000; stop $2 away -> 500 shares ($50k = 50% of book)
    # 20% size cap -> $20k / $100 = 200 shares wins
    assert rules.size_position(100_000, 100.0, 2.0, risk_pct=1.0, max_position_pct=20.0) == 200
    # wide stop: $1,000 / $10 = 100 shares ($10k, under the cap)
    assert rules.size_position(100_000, 100.0, 10.0, risk_pct=1.0, max_position_pct=20.0) == 100
    assert rules.size_position(100_000, 100.0, 0, risk_pct=1.0, max_position_pct=20.0) == 0


def test_chase_check_measures_move_in_signal_direction():
    # long, price went 100 -> 101 with ATR 2 = +0.5 ATR: fine under 0.75
    ok, moved = rules.chase_check(LONG, 100, 101, 2.0, 0.75)
    assert ok and moved == pytest.approx(0.5)
    # long, 100 -> 102 = +1.0 ATR: already ran
    ok, moved = rules.chase_check(LONG, 100, 102, 2.0, 0.75)
    assert not ok and moved == pytest.approx(1.0)
    # short, price FELL 100 -> 98 = +1.0 ATR in the short's favour: already ran
    ok, moved = rules.chase_check(SHORT, 100, 98, 2.0, 0.75)
    assert not ok and moved == pytest.approx(1.0)
    # short, price rose 100 -> 101 = -0.5 (against us): not a chase
    ok, moved = rules.chase_check(SHORT, 100, 101, 2.0, 0.75)
    assert ok and moved == pytest.approx(-0.5)


def test_fills_cross_the_spread_the_expensive_way():
    q = {"bid": 99.9, "ask": 100.1}
    assert rules.entry_fill(LONG, q) == 100.1 and rules.exit_fill(LONG, q) == 99.9
    assert rules.entry_fill(SHORT, q) == 99.9 and rules.exit_fill(SHORT, q) == 100.1
    assert rules.spread_pct(q) == pytest.approx(0.2)
    assert rules.spread_pct({"bid": 0, "ask": 100}) is None


def test_pnl_and_r_multiple_signs():
    assert rules.pnl_usd(LONG, 100, 104, 50) == 200
    assert rules.pnl_usd(SHORT, 100, 104, 50) == -200
    assert rules.r_multiple(LONG, 100, 104, 2.0) == 2.0
    assert rules.r_multiple(SHORT, 100, 97, 2.0) == 1.5


# --------------------------------------------------------------------------- #
# Calendar
# --------------------------------------------------------------------------- #

def test_add_trading_days_skips_weekends():
    fri = date(2026, 12, 11)
    assert rules.add_trading_days(fri, 1) == date(2026, 12, 14)      # Monday
    assert rules.add_trading_days(fri, 10) == date(2026, 12, 25)


@pytest.mark.parametrize("stamp,expected", [
    ("2026-12-11 10:00", "regular"),     # Friday
    ("2026-12-11 08:00", "pre"),
    ("2026-12-11 17:00", "post"),
    ("2026-12-10 22:00", "overnight"),   # Thursday night
    ("2026-12-11 21:00", "weekend"),     # Friday after 20:00
    ("2026-12-12 12:00", "weekend"),     # Saturday
    ("2026-12-13 19:00", "weekend"),     # Sunday before 20:00
    ("2026-12-13 21:00", "overnight"),   # Sunday night session
])
def test_session(stamp, expected):
    ts = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=ET)
    assert rules.session(ts) == expected


# --------------------------------------------------------------------------- #
# Exit rules
# --------------------------------------------------------------------------- #

KW = dict(breakeven_r=1.0, quick_profit_r=1.5, eod_profit_r=1.0, max_exit_spread_pct=1.0)


def _trade(side=LONG, **over):
    t = {"side": side, "entry_price": 100.0, "init_stop_dist": 2.0,
         "stop_price": 100.0 - side * 2.0, "target_price": 100.0 + side * 4.0,
         "entry_day": "2026-12-10", "deadline": "2026-12-24", "breakeven_done": 0}
    t.update(over)
    return t


def _at(stamp):
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=ET)


def _q(bid, ask):
    return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2}


def test_hold_when_nothing_triggers():
    assert rules.evaluate_exit(_trade(), _q(100.4, 100.6), _at("2026-12-11 11:00"), **KW) is None


def test_long_stop_fills_at_the_real_gapped_bid():
    # stop 98, but the stock gapped to 95.0/95.2 -> exit at the 95.0 bid, not 98
    act = rules.evaluate_exit(_trade(), _q(95.0, 95.2), _at("2026-12-11 09:31"), **KW)
    assert act == {"action": "exit", "reason": "stop", "price": 95.0}


def test_short_stop_fills_at_the_ask():
    act = rules.evaluate_exit(_trade(SHORT), _q(102.4, 102.6), _at("2026-12-11 11:00"), **KW)
    assert act == {"action": "exit", "reason": "stop", "price": 102.6}


def test_one_thin_bid_does_not_fake_a_stop():
    # bid 97.5 is under the 98 stop but the ask (100.0) is not -> hold
    assert rules.evaluate_exit(_trade(), _q(97.5, 100.0), _at("2026-12-11 03:00"), **KW) is None


def test_wide_overnight_book_fakes_neither_stop_nor_target():
    # 04:05 ET book 85.00 / 100.50: the mid (92.75) is far under the 98 stop,
    # but nobody is OFFERING below 98 -> not a stop. (Booking -7.5R here would
    # be a fiction.) Mirror for a short: 99.8 / 115.
    assert rules.evaluate_exit(_trade(), _q(85.0, 100.5), _at("2026-12-11 04:05"), **KW) is None
    assert rules.evaluate_exit(_trade(SHORT), _q(99.8, 115.0), _at("2026-12-11 04:05"), **KW) is None
    # book 99.9 / 110: mid 104.95 is over the 104 target, but you could only
    # SELL at 99.9 -> not a target.
    assert rules.evaluate_exit(_trade(), _q(99.9, 110.0), _at("2026-12-11 04:05"), **KW) is None
    # A genuine collapse still stops out, at the real bid.
    act = rules.evaluate_exit(_trade(), _q(85.0, 86.0), _at("2026-12-11 04:05"), **KW)
    assert act == {"action": "exit", "reason": "stop", "price": 85.0}


def test_planned_exits_wait_for_an_orderly_book():
    late = _at("2026-12-28 05:00")                      # past the 12-24 deadline
    thin, tight = _q(99.0, 101.5), _q(100.4, 100.6)     # 2.5% vs 0.2% spread
    assert rules.evaluate_exit(_trade(), thin, late, **KW) is None
    assert rules.evaluate_exit(_trade(), tight, late, **KW)["reason"] == "time_limit"
    assert rules.evaluate_exit(_trade(), thin, late, exit_requested="manual", **KW) is None
    act = rules.evaluate_exit(_trade(), tight, _at("2026-12-11 11:00"),
                              exit_requested="news_exit", **KW)
    assert act == {"action": "exit", "reason": "news_exit", "price": 100.4}


def test_target_hit_long_and_short():
    act = rules.evaluate_exit(_trade(), _q(104.1, 104.3), _at("2026-12-11 11:00"), **KW)
    assert act["reason"] == "target" and act["price"] == 104.1
    act = rules.evaluate_exit(_trade(SHORT), _q(95.7, 95.9), _at("2026-12-11 11:00"), **KW)
    assert act["reason"] == "target" and act["price"] == 95.9


def test_quick_profit_only_on_entry_day():
    q = _q(103.1, 103.2)                      # exit at 103.1 = +1.55R
    same_day = rules.evaluate_exit(_trade(), q, _at("2026-12-10 13:00"), **KW)
    assert same_day["reason"] == "quick_profit" and same_day["price"] == 103.1
    # next day the same price is not a forced exit; the stop moves to entry
    next_day = rules.evaluate_exit(_trade(), q, _at("2026-12-11 13:00"), **KW)
    assert next_day == {"action": "move_stop", "stop": 100.0}


def test_day_end_profit_window():
    q = _q(102.1, 102.2)                      # +1.05R real
    assert rules.evaluate_exit(_trade(), q, _at("2026-12-10 15:55"), **KW)["reason"] == "day_end_profit"
    # same price at 14:00 on entry day: not yet — only the breakeven move
    assert rules.evaluate_exit(_trade(), q, _at("2026-12-10 14:00"), **KW)["action"] == "move_stop"


def test_breakeven_then_breakeven_stop():
    act = rules.evaluate_exit(_trade(), _q(101.95, 102.05), _at("2026-12-11 11:00"), **KW)
    assert act == {"action": "move_stop", "stop": 100.0}
    moved = _trade(stop_price=100.0, breakeven_done=1)
    # no second move once done
    assert rules.evaluate_exit(moved, _q(102.5, 102.6), _at("2026-12-11 11:00"), **KW) is None
    # falls back to entry -> scratched
    act = rules.evaluate_exit(moved, _q(99.9, 100.0), _at("2026-12-11 12:00"), **KW)
    assert act["reason"] == "breakeven_stop" and act["price"] == 99.9


def test_time_limit_and_pre_earnings():
    q = _q(100.4, 100.6)
    assert rules.evaluate_exit(_trade(), q, _at("2026-12-24 11:00"), **KW) is None   # deadline day itself: still held
    assert rules.evaluate_exit(_trade(), q, _at("2026-12-28 11:00"), **KW)["reason"] == "time_limit"
    assert rules.evaluate_exit(_trade(), q, _at("2026-12-11 11:00"), earnings_exit=True, **KW)["reason"] == "pre_earnings"


# --------------------------------------------------------------------------- #
# Engine behaviour against a temp database (no network)
# --------------------------------------------------------------------------- #

@pytest.fixture()
def desk(tmp_path, monkeypatch):
    import engine.db.schema as schema
    from engine.db.schema import init_db
    db = tmp_path / "desk.sqlite"
    monkeypatch.setattr(schema, "DB_PATH", db)
    init_db(db)
    from engine.live.desk import engine as eng
    from engine.live.desk import store
    store._ready = False
    store.ensure_tables()
    eng._running.update(news=False, mark=False)
    eng._earn_cache.clear()
    monkeypatch.setattr(eng, "_now_et", lambda: _at("2026-12-10 11:00"))   # a Thursday
    return eng, store


def _sig(symbol="AAA", side=LONG, **over):
    s = {"symbol": symbol, "side": side, "conviction": 8, "thesis": "t",
         "expected_move_pct": 6.0, "horizon_days": 5, "ref_price": 100.0, "atr": 2.0,
         "plan": {"decision_price": 100.0}}
    s.update(over)
    return s


def _fresh(bid, ask, held_secs=0):
    return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2, "fresh": True,
            "source": "book", "age_s": 0, "fetched_at": time.time() - held_secs}


def test_fill_opens_a_correctly_sized_long(desk):
    eng, store = desk
    res = asyncio.run(eng._try_fill(_sig(), _fresh(100.0, 100.1)))
    assert res["status"] == "filled"
    t = store.open_trades()[0]
    # entry at the 100.1 ask; stop 1 ATR = 98.1; target 2 ATR = 104.1
    assert (t["entry_price"], t["stop_price"], t["target_price"]) == (100.1, 98.1, 104.1)
    # $1,000 risk / $2 = 500 sh, capped at 20% of $100k / 100.1 = 199
    assert t["qty"] == 199
    assert t["entry_day"] == "2026-12-10" and t["deadline"] == "2026-12-17"   # +5 weekdays


def test_fill_waits_when_quote_is_bad_or_price_ran(desk):
    eng, store = desk
    assert asyncio.run(eng._try_fill(_sig(), None))["status"] == "pending"
    stale = {**_fresh(100.0, 100.1), "fresh": False}
    assert asyncio.run(eng._try_fill(_sig(), stale))["status"] == "pending"
    wide = asyncio.run(eng._try_fill(_sig(), _fresh(99.0, 101.0)))        # 2% spread
    assert wide["status"] == "pending" and "spread" in wide["reason"]
    ran = asyncio.run(eng._try_fill(_sig(), _fresh(101.9, 102.0)))        # ~+0.98 ATR
    assert ran["status"] == "pending" and "already ran" in ran["reason"]
    against = asyncio.run(eng._try_fill(_sig(), _fresh(97.4, 97.5)))      # -1.3 ATR
    assert against["status"] == "pending" and "against" in against["reason"]
    assert store.open_trades() == []


def test_expected_move_left_is_measured_from_the_real_entry(desk):
    eng, store = desk
    # decided at 100 expecting +4%; by fill the ask is 101 -> 3% of 100 left... 4 - 1 = 3%
    # 3% of 101 = $3.03 target distance vs $2 stop = 1.515:1 -> still taken
    res = asyncio.run(eng._try_fill(_sig(expected_move_pct=4.0), _fresh(100.9, 101.0)))
    assert res["status"] == "filled"
    assert store.open_trades()[0]["target_price"] == pytest.approx(104.03)
    # expecting only +3.5%: 2.5% left = $2.525 -> 1.26:1 -> rejected for good
    res = asyncio.run(eng._try_fill(_sig("BBB", expected_move_pct=3.5), _fresh(100.9, 101.0)))
    assert res["status"] == "rejected" and "reward too small" in res["reason"]


def test_caps_one_per_symbol_daily_cap_and_max_open(desk):
    eng, store = desk
    q = _fresh(100.0, 100.1)
    assert asyncio.run(eng._try_fill(_sig("AAA"), q))["status"] == "filled"
    dup = asyncio.run(eng._try_fill(_sig("AAA"), q))
    assert dup["status"] == "rejected" and "already holding" in dup["reason"]
    assert asyncio.run(eng._try_fill(_sig("BBB", SHORT), q))["status"] == "filled"
    assert asyncio.run(eng._try_fill(_sig("CCC"), q))["status"] == "filled"
    capped = asyncio.run(eng._try_fill(_sig("DDD"), q))                   # 4th today
    assert capped["status"] == "rejected" and "daily cap" in capped["reason"]
    assert len(store.open_trades()) == 3


def test_short_trade_closes_with_correct_pnl(desk):
    eng, store = desk
    asyncio.run(eng._try_fill(_sig("SSS", SHORT), _fresh(100.0, 100.1)))
    t = store.open_trades()[0]
    # short fills at the 100.0 bid; stop 102, target 96; qty = min(500, 200) = 200
    assert (t["entry_price"], t["stop_price"], t["target_price"], t["qty"]) == (100.0, 102.0, 96.0, 200)
    res = asyncio.run(eng._close(t, 97.0, "target"))
    assert res["pnl_usd"] == 600.0 and res["r_multiple"] == 1.5           # (100-97)*200, 3/2
    assert store.open_trades() == [] and store.realized_pnl() == 600.0


def test_stats_and_go_live_gate(desk):
    eng, store = desk
    from engine.live.desk import stats
    for i, (side, exit_px) in enumerate([(LONG, 104.1), (LONG, 98.1), (SHORT, 96.0)]):
        asyncio.run(eng._try_fill(_sig(f"S{i}", side), _fresh(100.0, 100.1)))
        asyncio.run(eng._close(store.open_trades()[0], exit_px, "target"))
    s = stats.summary()
    # Position size follows the CURRENT paper equity, so it grows after a win:
    #   long win:  199 sh x (104.1-100.1) = +796 (+2R)      equity 100,796
    #   long loss: 20% of 100,796 / 100.1 = 201 sh x -2 = -402 (-1R)   equity 100,394
    #   short win: 20% of 100,394 / 100.0 = 200 sh x 4 = +800 (+2R)
    assert s["overall"]["trades"] == 3 and s["overall"]["wins"] == 2
    assert s["realized_pnl"] == pytest.approx(1194.0)
    assert s["overall"]["expectancy_r"] == pytest.approx(1.0)
    assert s["overall"]["profit_factor"] == pytest.approx(1596 / 402, abs=0.01)
    # peak 100,796 -> 100,394: drawdown 402/100,796 = 0.40%
    assert s["max_drawdown_pct"] == pytest.approx(0.40, abs=0.01)
    assert s["short"]["trades"] == 1 and s["long"]["trades"] == 2
    assert s["go_live_gate"]["ready"] is False                            # only 3 of 40 trades


def test_mark_cycle_applies_exits_and_fills_waiting_signals(desk, monkeypatch):
    eng, store = desk
    from engine.live.desk import market
    asyncio.run(eng._try_fill(_sig("AAA"), _fresh(100.0, 100.1)))         # long from 100.1
    store.add_signal({**_sig("BBB", SHORT), "status": "pending",
                      "expires_at": "2099-01-01T00:00:00Z"})
    store.add_signal({**_sig("CCC"), "status": "pending",
                      "expires_at": "2000-01-01T00:00:00Z"})              # long expired

    async def fake_quotes(raw, symbols):
        book = {"AAA": _fresh(104.2, 104.3), "BBB": _fresh(100.0, 100.1),
                "CCC": _fresh(100.0, 100.1)}
        return {s: book[s] for s in symbols if s in book}

    async def fake_earn(raw, symbols):
        return {s: {"next": None, "last": None} for s in symbols}

    monkeypatch.setattr(market, "quotes", fake_quotes)
    monkeypatch.setattr(market, "earnings_map", fake_earn)
    out = asyncio.run(eng.mark_cycle())
    assert out["closed"] == 1 and out["filled"] == 1 and out["expired"] == 1
    closed = store.closed_trades()
    assert closed[0]["symbol"] == "AAA" and closed[0]["exit_reason"] == "target"
    assert closed[0]["exit_price"] == 104.2
    assert [t["symbol"] for t in store.open_trades()] == ["BBB"]
    statuses = {s["symbol"]: s["status"] for s in store.signals()}
    assert statuses == {"BBB": "filled", "CCC": "expired"}


def test_pre_earnings_exit_rule(desk):
    eng, _ = desk
    t = {"earnings_ack": None}
    thu_morning, thu_late = _at("2026-12-10 11:00"), _at("2026-12-10 15:45")
    assert eng._pre_earnings_exit(t, "2026-12-10", thu_morning) is True     # prints today
    assert eng._pre_earnings_exit(t, "2026-12-11", thu_morning) is False    # tomorrow, too early
    assert eng._pre_earnings_exit(t, "2026-12-11", thu_late) is True        # tomorrow, into the close
    assert eng._pre_earnings_exit(t, "2026-12-18", thu_late) is False
    # a trade opened ON that earnings news is not kicked out by it
    assert eng._pre_earnings_exit({"earnings_ack": "2026-12-10"}, "2026-12-10", thu_morning) is False


# --------------------------------------------------------------------------- #
# Regressions for the issues an independent review found
# --------------------------------------------------------------------------- #

def test_a_quote_that_aged_during_the_ai_read_cannot_fill(desk):
    eng, store = desk
    # fetched 400 s ago (the deep read ran long): no longer a tradable quote
    res = asyncio.run(eng._try_fill(_sig(), _fresh(100.0, 100.1, held_secs=400)))
    assert res["status"] == "pending" and "no live quote" in res["reason"]
    assert store.open_trades() == []


def test_double_close_books_only_once(desk):
    eng, store = desk
    asyncio.run(eng._try_fill(_sig("AAA"), _fresh(100.0, 100.1)))
    t = store.open_trades()[0]
    first = asyncio.run(eng._close(t, 104.1, "target"))
    second = asyncio.run(eng._close(t, 90.0, "manual"))      # stale snapshot, racing exit
    assert first["pnl_usd"] == 796.0 and second is None
    closed = store.closed_trades()
    assert len(closed) == 1 and closed[0]["exit_reason"] == "target"
    assert store.realized_pnl() == 796.0
    assert [e["kind"] for e in store.recent_events()].count("exit") == 1


def test_only_a_print_that_already_happened_waives_the_blackout(desk):
    eng, _ = desk                                            # "today" is 2026-12-10
    assert eng._print_is_the_news({"next": "2026-12-10"}, "earnings beat") is True
    assert eng._print_is_the_news({"next": "2026-12-09"}, "Q4 results") is True
    # print is TOMORROW: a headline mentioning the quarter must not open the gate
    assert eng._print_is_the_news({"next": "2026-12-11"}, "target raised ahead of quarter results") is False
    assert eng._print_is_the_news({"next": "2026-12-18"}, "raises guidance") is False
    assert eng._print_is_the_news({"next": "2026-12-10"}, "CEO resigns") is False
    assert eng._print_is_the_news({"next": None}, "earnings") is False


def test_newer_news_cancels_a_waiting_signal(desk):
    eng, store = desk
    store.add_signal({**_sig("AAA"), "status": "pending", "expires_at": "2099-01-01T00:00:00Z"})
    store.add_signal({**_sig("BBB"), "status": "pending", "expires_at": "2099-01-01T00:00:00Z"})
    assert store.supersede_pending("AAA", "overtaken by newer news (pass)") == 1
    by = {s["symbol"]: s["status"] for s in store.signals()}
    assert by == {"AAA": "superseded", "BBB": "pending"}


def test_failed_earnings_lookup_is_never_cached_as_no_earnings(desk, monkeypatch):
    eng, _ = desk
    from engine.live.desk import market
    answers = [{"AAA": {"next": "2026-12-11", "last": None}}, {"AAA": None}]

    async def fake(raw, symbols):
        return answers.pop(0)

    monkeypatch.setattr(market, "earnings_map", fake)
    first = asyncio.run(eng._earnings_for(None, ["AAA"]))
    assert first["AAA"]["next"] == "2026-12-11"
    eng._earn_cache["AAA"] = (0.0, eng._earn_cache["AAA"][1])     # force a refresh
    second = asyncio.run(eng._earnings_for(None, ["AAA"]))        # lookup FAILS
    assert second["AAA"]["next"] == "2026-12-11"                  # last good answer kept
    # and with no earlier answer at all, the result is "unknown", not "none due"
    async def always_fail(raw, symbols):
        return {s: None for s in symbols}
    monkeypatch.setattr(market, "earnings_map", always_fail)
    assert asyncio.run(eng._earnings_for(None, ["ZZZ"]))["ZZZ"] is None


class _FakeFMP:
    def __init__(self, routes):
        self.routes = routes

    async def _get(self, path, params=None):
        val = self.routes[path]
        if isinstance(val, Exception):
            raise val
        return val


def _reg(price, age):
    return [{"symbol": "AAA", "price": price, "previousClose": 99.0,
             "changePercentage": 1.0, "timestamp": time.time() - age}]


def _book(bid, ask, age):
    return [{"symbol": "AAA", "bidPrice": bid, "askPrice": ask,
             "timestamp": (time.time() - age) * 1000}]


def test_quotes_freshness_and_fallback_rules(monkeypatch):
    from engine.live.desk import market

    def run(reg, ext, sess):
        monkeypatch.setattr(market, "session", lambda ts: sess)
        raw = _FakeFMP({"/batch-quote": reg, "/batch-aftermarket-quote": ext})
        return asyncio.run(market.quotes(raw, ["AAA"]))["AAA"]

    q = run(_reg(100, 5), _book(100.0, 100.2, 3), "pre")
    assert q["fresh"] and q["source"] == "book" and q["mid"] == pytest.approx(100.1)
    # crossed book + regular session + recent print -> last-trade fallback, with a spread
    q = run(_reg(100, 5), _book(100.2, 100.0, 3), "regular")
    assert q["fresh"] and q["source"] == "last" and q["ask"] > 100 > q["bid"]
    # same thing AFTER HOURS -> the 16:00 print says nothing about now: not tradable
    q = run(_reg(100, 60), _book(0, 0, 3), "post")
    assert q["fresh"] is False
    # live-book call FAILED in the regular session -> no fallback either
    q = run(_reg(100, 5), RuntimeError("429"), "regular")
    assert q["fresh"] is False
    # stale book -> not fresh; timestamp far in the "future" (wrong unit) -> not fresh
    assert run(_reg(100, 9999), _book(100.0, 100.2, 900), "pre")["fresh"] is False
    assert run(_reg(100, 9999), _book(100.0, 100.2, -5000), "pre")["fresh"] is False


def test_trade_with_no_quote_long_past_deadline_is_force_closed(desk):
    eng, store = desk
    asyncio.run(eng._try_fill(_sig("AAA"), _fresh(100.0, 100.1)))
    t = store.open_trades()[0]                                   # deadline 2026-12-17
    assert asyncio.run(eng._mark_trade(t, None, None, _at("2026-12-20 11:00"))) is False
    assert asyncio.run(eng._mark_trade(t, None, None, _at("2026-12-23 11:00"))) is True
    c = store.closed_trades()[0]
    assert c["exit_reason"] == "stale_forced" and c["exit_price"] == 100.1 and c["pnl_usd"] == 0.0


def test_one_bad_row_does_not_stop_other_exits(desk, monkeypatch):
    eng, store = desk
    from engine.live.desk import market
    asyncio.run(eng._try_fill(_sig("AAA"), _fresh(100.0, 100.1)))
    asyncio.run(eng._try_fill(_sig("BBB"), _fresh(100.0, 100.1)))
    store.update_trade(store.open_trades()[0]["id"], deadline="not-a-date", last_price=None)

    async def fake_quotes(raw, symbols):
        return {"BBB": _fresh(104.2, 104.3)}                     # AAA has no quote

    async def fake_earn(raw, symbols):
        return {s: {"next": None, "last": None} for s in symbols}

    monkeypatch.setattr(market, "quotes", fake_quotes)
    monkeypatch.setattr(market, "earnings_map", fake_earn)
    out = asyncio.run(eng.mark_cycle())
    assert out["closed"] == 1 and "1 item(s) failed" in out["error"]
    assert [t["symbol"] for t in store.open_trades()] == ["AAA"]


def test_drawdown_counts_open_losers_and_start_capital_is_frozen(desk):
    eng, store = desk
    from engine.live.desk import config, stats
    asyncio.run(eng._try_fill(_sig("AAA"), _fresh(100.0, 100.1)))       # 199 sh from 100.1
    store.update_trade(store.open_trades()[0]["id"], last_price=95.1)   # -5 x 199 = -995 open
    s = stats.summary()
    assert s["unrealized_pnl"] == pytest.approx(-995.0)
    assert s["max_drawdown_pct"] == pytest.approx(0.995, abs=0.006)     # 995 / 100,000 = 0.995%
    # editing the setting after the first trade must not rewrite history
    config.update({"desk_paper_capital": 250000})
    assert stats.summary()["start_capital"] == 100000.0
    assert eng._equity() == 100000.0


def test_model_slot_wait_times_out_and_never_leaks():
    from engine.live.llm import local_llm as L
    taken = 0
    while L._gate.acquire(blocking=False):
        taken += 1
    try:
        assert asyncio.run(L._acquire_slot(0.05)) is False              # box busy -> give up
    finally:
        for _ in range(taken):
            L._gate.release()
    assert asyncio.run(L._acquire_slot(0.05)) is True                   # free again
    L._gate.release()
    again = 0
    while L._gate.acquire(blocking=False):
        again += 1
    for _ in range(again):
        L._gate.release()
    assert again == taken                                               # nothing leaked


# --------------------------------------------------------------------------- #
# Telegram topic for the desk
# --------------------------------------------------------------------------- #

class _FakeTelegram:
    """Stands in for the Bot API. `chats` maps chat id -> getChat result."""

    def __init__(self, chats, bot_member, thread_id=77, send_ok=True):
        self.chats, self.bot_member = chats, bot_member
        self.thread_id, self.send_ok = thread_id, send_ok
        self.calls = []

    async def __call__(self, client, method, **params):
        self.calls.append((method, params))
        if method == "getChat":
            res = self.chats.get(params["chat_id"])
            return {"ok": True, "result": res} if res else {"ok": False, "description": "chat not found"}
        if method == "getMe":
            return {"ok": True, "result": {"id": 1}}
        if method == "getChatMember":
            return {"ok": True, "result": self.bot_member}
        if method == "createForumTopic":
            return {"ok": True, "result": {"message_thread_id": self.thread_id, "name": params["name"]}}
        if method == "sendMessage":
            return ({"ok": True} if self.send_ok
                    else {"ok": False, "description": "Bad Request: message thread not found"})
        raise AssertionError(method)


@pytest.fixture
def tg(desk, monkeypatch):
    from engine.live import telegram as tgmod
    from engine.live.desk import config, notify
    monkeypatch.setattr(tgmod.TelegramClient, "enabled", property(lambda self: True))
    monkeypatch.setattr(tgmod.TelegramClient, "resolve_targets", lambda self, kind="manual": ["-100"])
    monkeypatch.setattr(tgmod.TelegramClient, "_log", lambda self, *a, **k: None)
    sent = []

    async def fake_send_message(self, text, kind="manual", symbol=None, parse_mode=None):
        sent.append(text)
        return True

    monkeypatch.setattr(tgmod.TelegramClient, "send_message", fake_send_message)
    config.update({"desk_telegram": True, "desk_telegram_use_topic": True})
    return notify, sent, monkeypatch


ADMIN = {"status": "administrator", "can_manage_topics": True}
FORUM = {"-100": {"type": "supergroup", "title": "Akash Alerts", "is_forum": True}}


def test_topic_is_created_once_and_messages_go_into_it(tg):
    notify, sent, mp = tg
    fake = _FakeTelegram(FORUM, ADMIN)
    mp.setattr(notify, "_call", fake)
    res = asyncio.run(notify.ensure_topic())
    assert res == {"ok": True, "existing": False, "name": "Signal Desk", "group": "Akash Alerts"}
    assert asyncio.run(notify.ensure_topic())["existing"] is True          # never a second topic
    assert [m for m, _ in fake.calls].count("createForumTopic") == 1
    assert asyncio.run(notify.send("hello", "AAA")) is True
    method, params = fake.calls[-1]
    assert method == "sendMessage"
    assert params == {"chat_id": "-100", "text": "hello", "message_thread_id": 77}
    assert sent == []                                                       # not ALSO sent to the main chat
    st = notify.status()
    assert st["topic"]["name"] == "Signal Desk" and "chat" not in st["topic"]


def test_topic_needs_a_forum_group_and_an_admin_bot(tg):
    notify, sent, mp = tg
    plain = {"-100": {"type": "supergroup", "title": "Akash Alerts"}}       # Topics off
    fake = _FakeTelegram(plain, ADMIN); mp.setattr(notify, "_call", fake)
    res = asyncio.run(notify.ensure_topic())
    assert res["ok"] is False and "Topics switched on" in res["error"]
    fake = _FakeTelegram(FORUM, {"status": "member"}); mp.setattr(notify, "_call", fake)
    res = asyncio.run(notify.ensure_topic(force_retry=True))
    assert res["ok"] is False and "Manage Topics" in res["error"]
    assert not any(m == "createForumTopic" for m, _ in fake.calls)
    # a failure is not retried every minute...
    assert asyncio.run(notify.ensure_topic()).get("skipped") == "waiting to retry"
    # ...and meanwhile messages still reach the main chat
    assert asyncio.run(notify.send("hello", "AAA")) is True and sent == ["hello"]


def test_deleted_topic_falls_back_and_is_forgotten(tg):
    notify, sent, mp = tg
    mp.setattr(notify, "_call", _FakeTelegram(FORUM, ADMIN))
    asyncio.run(notify.ensure_topic())
    mp.setattr(notify, "_call", _FakeTelegram(FORUM, ADMIN, send_ok=False))
    assert asyncio.run(notify.send("hello", "AAA")) is True
    assert sent == ["hello"] and notify.topic() is None


def test_topic_never_reaches_a_chat_that_is_no_longer_allowed(tg):
    notify, sent, mp = tg
    from engine.live import telegram as tgmod
    fake = _FakeTelegram(FORUM, ADMIN); mp.setattr(notify, "_call", fake)
    asyncio.run(notify.ensure_topic())
    mp.setattr(tgmod.TelegramClient, "resolve_targets", lambda self, kind="manual": ["-200"])
    asyncio.run(notify.send("hello", "AAA"))
    assert not any(m == "sendMessage" for m, _ in fake.calls) and sent == ["hello"]


def test_telegram_off_sends_nothing(tg):
    notify, sent, mp = tg
    from engine.live.desk import config
    fake = _FakeTelegram(FORUM, ADMIN); mp.setattr(notify, "_call", fake)
    config.update({"desk_telegram": False})
    assert asyncio.run(notify.send("hello")) is False
    assert asyncio.run(notify.ensure_topic()).get("skipped") == "topic not requested"
    assert fake.calls == [] and sent == []
