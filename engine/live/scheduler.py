"""APScheduler wrapper — drives the daily morning + evening cycles.

Lifecycle:
    - api/main.py starts the scheduler on FastAPI startup if ENABLE_SCHEDULER=true
    - The scheduler triggers:
        * Morning cycle daily at SCHEDULER_MORNING_HOUR:SCHEDULER_MORNING_MINUTE ET
        * Evening cycle (over the watchlist) daily at SCHEDULER_EVENING_*
    - Weekly review (Friday) is wired but defaults to a no-op until Agent 14 lands

All jobs are submitted via the existing in-process job managers — same code
path the UI uses for manual triggers. So scheduled runs behave identically.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import settings as live_settings
from .quant_source import find_candidates_today
from .watchlist import list_enabled_symbols

log = logging.getLogger(__name__)

# Module-level singleton — built lazily on first start_scheduler() call.
_scheduler: Optional[AsyncIOScheduler] = None
_last_runs: dict[str, dict[str, Any]] = {}


# --------------------------------------------------------------------------- #
# Job functions
# --------------------------------------------------------------------------- #


async def _job_morning_cycle() -> None:
    """Kick off the 4-agent morning cycle via the job manager."""
    # Import lazily — these modules import scheduler indirectly, avoid cycles.
    from api.ai_jobs import morning_job_manager

    log.info("scheduler: kicking off morning cycle")
    job_id = morning_job_manager.submit()
    _last_runs["morning_cycle"] = {
        "at": datetime.utcnow().isoformat(),
        "job_id": job_id,
    }


async def _job_evening_watchlist() -> None:
    """Loop through enabled watchlist symbols + quant candidates.

    We don't await each one to completion — the AIJobManager runs them in
    worker threads. We just submit with a small delay between to space out
    LLM API load.
    """
    from api.ai_jobs import ai_job_manager

    # Watchlist symbols + quant candidates, deduped (watchlist first)
    watchlist = [s.upper() for s in list_enabled_symbols()]
    quant_candidates = await _quant_candidates_or_empty()
    quant_symbols = [c.symbol for c in quant_candidates]

    seen: set[str] = set()
    combined: list[tuple[str, str, str]] = []   # (symbol, source, notes)
    for s in watchlist:
        if s not in seen:
            combined.append((s, "scheduled", "Evening watchlist"))
            seen.add(s)
    for c in quant_candidates:
        if c.symbol not in seen:
            note = f"Quant: score {c.score:.3f}, rank {c.rank}, " \
                    f"breakout={'Y' if c.breakout_ok else 'N'}"
            combined.append((c.symbol, "quant", note))
            seen.add(c.symbol)

    log.info(
        "scheduler: evening cycle — %d watchlist + %d quant = %d unique",
        len(watchlist), len(quant_symbols), len(combined),
    )
    submitted: list[dict[str, str]] = []
    gap = live_settings.get_evening_gap_secs()
    for sym, source, notes in combined:
        try:
            ai_job_manager.submit(sym, source, notes)
            submitted.append({"symbol": sym, "source": source})
        except Exception as e:  # noqa: BLE001
            log.warning("scheduler: failed to submit %s: %s", sym, e)
        await asyncio.sleep(gap)

    _last_runs["evening_cycle"] = {
        "at": datetime.utcnow().isoformat(),
        "symbols_submitted": submitted,
        "watchlist_count": len(watchlist),
        "quant_count": len(quant_symbols),
    }


async def _quant_candidates_or_empty() -> list:
    """Run the quant scanner. Never raise — if it fails, return []."""
    try:
        candidates = await find_candidates_today(
            universe_name="SP100", max_candidates=15,
        )
        return candidates
    except Exception as e:  # noqa: BLE001
        log.warning("scheduler: quant scan failed: %s", e)
        return []


async def _job_weekly_review() -> None:
    """Friday weekly review. Pushes to Telegram automatically inside the cycle."""
    from .pipeline_weekly import run_weekly_cycle
    log.info("scheduler: kicking off weekly review")
    try:
        await run_weekly_cycle()
        _last_runs["weekly_review"] = {"at": datetime.utcnow().isoformat()}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: weekly review failed: %s", e)


async def _job_auto_trade_reconcile() -> None:
    """Reconcile orders and evaluate Strategy 4 exits while exposure exists."""
    try:
        from .alpaca import AlpacaPaperClient
        from .auto_trade_outbox import deliver_pending
        from .pair_execution import list_pairs, monitor_pair, reconcile_all

        def reconcile_and_monitor() -> dict[str, int]:
            broker = AlpacaPaperClient()
            reconciled = reconcile_all(broker)
            monitored = 0
            if broker.get_clock().is_open:
                for pair in list_pairs():
                    if pair["state"] == "OPEN":
                        monitor_pair(pair["pair_trade_id"], broker)
                        monitored += 1
            return {"reconciled": len(reconciled), "monitored": monitored}

        result = await asyncio.to_thread(reconcile_and_monitor)
        delivered = await deliver_pending()
        _last_runs["auto_trade_reconcile"] = {
            "at": datetime.utcnow().isoformat(), **result, **delivered,
        }
    except Exception as exc:  # credentials and broker payloads stay out of logs
        from .auto_trade_outbox import enqueue_system_alert
        enqueue_system_alert("reconciliation_outage", "Alpaca reconciliation failed; automatic entries remain guarded.", datetime.utcnow().strftime("%Y%m%d%H"))
        log.warning("scheduler: auto-trade reconciliation failed: %s", type(exc).__name__)


async def _job_auto_trade_daily_report() -> None:
    from .alpaca import AlpacaPaperClient
    from .auto_trade_outbox import deliver_pending
    from .auto_trade_phase4 import claim_job, enqueue_daily_report, finish_job, report_slot
    slot = report_slot()
    if not claim_job("daily_report", slot):
        return
    try:
        await asyncio.to_thread(enqueue_daily_report, AlpacaPaperClient())
        await deliver_pending()
        finish_job("daily_report", slot)
        _last_runs["auto_trade_daily_report"] = {"at": datetime.utcnow().isoformat()}
    except Exception as exc:
        finish_job("daily_report", slot, exc)
        from .auto_trade_outbox import enqueue_system_alert
        enqueue_system_alert("daily_report_failure", "The 10:00 IST Alpaca account report failed.", slot)
        log.warning("scheduler: auto-trade daily report failed: %s", type(exc).__name__)


async def _job_auto_trade_premarket() -> None:
    """Scan once in the configured premarket window for today's US session."""
    from ..config import load_auto_trade_config
    from .alpaca import AlpacaPaperClient
    from .auto_trade_phase4 import claim_job, finish_job
    from .strategy_v4_live import StrategyV4DryScanner
    from .auto_trade_outbox import deliver_pending, enqueue_system_alert
    config = load_auto_trade_config()
    if not config.enabled or not config.ready:
        return
    try:
        broker = AlpacaPaperClient(config)
        clock = await asyncio.to_thread(broker.get_clock)
        observed = datetime.fromisoformat(clock.timestamp.replace("Z", "+00:00"))
        opening = datetime.fromisoformat(clock.next_open.replace("Z", "+00:00"))
        minutes = (opening - observed).total_seconds() / 60
        market_zone = ZoneInfo("America/New_York")
        session = opening.astimezone(market_zone).date()
        if clock.is_open or observed.astimezone(market_zone).date() != session or not 0 < minutes <= config.premarket_minutes:
            return
        slot = session.isoformat()
        if not claim_job("premarket_scan", slot, lease_seconds=1800):
            return
        try:
            result = await asyncio.to_thread(StrategyV4DryScanner(broker=broker).run)
            from .pair_history_cache import refresh_history
            await asyncio.to_thread(refresh_history, broker)
            finish_job("premarket_scan", slot)
            _last_runs["auto_trade_premarket"] = {"at": datetime.utcnow().isoformat(),
                                                   "run_id": result.get("run_id")}
        except Exception as exc:
            finish_job("premarket_scan", slot, exc)
            enqueue_system_alert("scan_failure", "Strategy 4 premarket scan failed; entries were not submitted.", slot)
            await deliver_pending()
            log.warning("scheduler: auto-trade premarket scan failed: %s", type(exc).__name__)
    except Exception as exc:
        log.warning("scheduler: auto-trade premarket check failed: %s", type(exc).__name__)


async def _job_auto_trade_entries() -> None:
    """Submit qualified drafts during a narrow regular-session window only."""
    from ..config import load_auto_trade_config
    from .alpaca import AlpacaPaperClient
    from .auto_trade_phase4 import claim_job, finish_job
    from .pair_execution import get_control, list_pairs, submit_pair_entry
    from .auto_trade_outbox import deliver_pending
    config = load_auto_trade_config()
    if not config.enabled or not config.ready:
        return
    control = get_control()
    if not control["armed"] or control["kill_switch"]:
        return
    broker = AlpacaPaperClient(config)
    clock = await asyncio.to_thread(broker.get_clock)
    observed = datetime.fromisoformat(clock.timestamp.replace("Z", "+00:00"))
    market_now = observed.astimezone(ZoneInfo("America/New_York"))
    if not clock.is_open or market_now.weekday() >= 5 or (market_now.hour, market_now.minute) < (9, 30) \
            or (market_now.hour, market_now.minute) >= (9, 45):
        return
    for pair in list_pairs():
        if pair["state"] != "DRAFT" or pair["session_date"] != market_now.date().isoformat():
            continue
        slot = pair["pair_trade_id"]
        if not claim_job("entry", slot, lease_seconds=900):
            continue
        try:
            await asyncio.to_thread(submit_pair_entry, slot, broker)
            finish_job("entry", slot)
        except Exception as exc:
            finish_job("entry", slot, exc)
            log.warning("scheduler: auto-trade entry failed: %s", type(exc).__name__)
    await deliver_pending()


async def _job_auto_trade_calendar() -> None:
    from .alpaca import AlpacaPaperClient
    from .auto_trade_phase4 import claim_job, finish_job
    slot = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    if not claim_job("calendar_refresh", slot):
        return
    try:
        broker = AlpacaPaperClient()
        await asyncio.to_thread(broker.get_calendar, slot, slot)
        finish_job("calendar_refresh", slot)
        _last_runs["auto_trade_calendar"] = {"at": datetime.utcnow().isoformat()}
    except Exception as exc:
        finish_job("calendar_refresh", slot, exc)
        log.warning("scheduler: Alpaca calendar refresh failed: %s", type(exc).__name__)


async def _job_auto_trade_end_session() -> None:
    from .alpaca import AlpacaPaperClient
    from .auto_trade_outbox import deliver_pending
    from .auto_trade_phase4 import claim_job, finish_job
    from .pair_execution import reconcile_all
    slot = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    if not claim_job("end_session", slot, lease_seconds=1800):
        return
    try:
        result = await asyncio.to_thread(reconcile_all, AlpacaPaperClient())
        await deliver_pending()
        finish_job("end_session", slot)
        _last_runs["auto_trade_end_session"] = {"at": datetime.utcnow().isoformat(),
                                                  "reconciled": len(result)}
    except Exception as exc:
        finish_job("end_session", slot, exc)
        log.warning("scheduler: end-session reconciliation failed: %s", type(exc).__name__)


# ---- Options module jobs (fully additive — failures never touch the rest) -- #


async def _job_options_scan() -> None:
    """Evening earnings-straddle scan (16:45 ET, on fresh EOD chains)."""
    try:
        from .options.scanner import run_scan
        res = await run_scan(notify=True)
        _last_runs["options_scan"] = {
            "at": datetime.utcnow().isoformat(),
            "scanned": res.get("scanned"), "qualified": res.get("qualified")}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: options scan failed: %s", e)


async def _job_options_morning() -> None:
    """Morning mark: refresh open straddles + drift / date-revision / exit-day alerts."""
    try:
        from .options.positions import check_exit_alerts, mark_open_positions
        res = await mark_open_positions(notify=True)
        n = await check_exit_alerts(notify=True)
        _last_runs["options_morning"] = {
            "at": datetime.utcnow().isoformat(),
            "marked": res.get("marked"), "exit_alerts": n}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: options morning failed: %s", e)


async def _job_options_final_alert() -> None:
    """Final pre-deadline exit warning (14:45 ET, fresh values, no digest).
    Covers BOTH families: straddles and multi-leg structures — the intraday
    backstop so a deadline passed after the 09:20 sweep still alerts today."""
    try:
        from .options.positions import check_exit_alerts, mark_open_positions
        await mark_open_positions(notify=False)
        n = await check_exit_alerts(notify=True)
        from .options.structures import check_exit_alerts as structure_alerts
        ns = await structure_alerts(notify=True)
        _last_runs["options_final_alert"] = {
            "at": datetime.utcnow().isoformat(), "exit_alerts": n,
            "structure_exit_alerts": ns}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: options final alert failed: %s", e)


async def _job_pool_b_refresh() -> None:
    """Weekly re-qualification of the Pool B liquidity list (Mon 08:10 ET,
    fresh overnight OI). Membership is earned by measured liquidity."""
    try:
        from .options.pools import refresh_pool_b
        res = await refresh_pool_b()
        _last_runs["pool_b_refresh"] = {
            "at": datetime.utcnow().isoformat(), **res}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: pool B refresh failed: %s", e)


async def _job_mark_structures() -> None:
    """Morning mark for multi-leg paper structures (09:20 ET, after the
    straddle mark), then deadline exit suggestions (e.g. condors the morning
    after earnings)."""
    try:
        from .options.structures import (check_coverage_alerts,
                                         check_exit_alerts, mark_structures)
        res = await mark_structures()
        n = await check_exit_alerts(notify=True)
        nc = await check_coverage_alerts(notify=True)
        from .options.wheel import expiry_day_suggestions
        nw = await expiry_day_suggestions(notify=True)
        _last_runs["mark_structures"] = {
            "at": datetime.utcnow().isoformat(), **res, "exit_alerts": n,
            "coverage_alerts": nc, "wheel_suggestions": nw}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: structure mark failed: %s", e)


async def _job_strategy_board() -> None:
    """Evening Strategy Board build (17:05 ET, after the 16:45 scan)."""
    try:
        from .options.board import generate_board
        res = await generate_board(notify=True)
        _last_runs["strategy_board"] = {
            "at": datetime.utcnow().isoformat(), **res}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: strategy board failed: %s", e)


async def _job_report_card_sweep() -> None:
    """Overnight Report Card coverage batch (03:30 ET Tue–Sat): backtests ~20
    uncovered S&P 500 symbols, paced. Full-index evidence accumulates over
    weeks without competing for the daytime API budget."""
    try:
        from .options.report_card import run_report_card_batch
        res = await run_report_card_batch(limit=20)
        _last_runs["report_card_sweep"] = {
            "at": datetime.utcnow().isoformat(), **res}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: report card sweep failed: %s", e)


async def _job_options_weekly() -> None:
    """Friday options scorecard (16:30 ET): league table + week's boards +
    open exposure + report-card coverage, in plain English on Telegram."""
    try:
        from .options.report_card import aggregate_report_card
        from .options.store import league_record, list_positions
        from .options.structures import family_stats, list_structures
        from .telegram import telegram as _telegram

        league = family_stats()
        straddle = league_record()
        if straddle:
            league.setdefault("long_straddle", straddle)
        rc = aggregate_report_card()
        open_straddles = list_positions("open")
        open_structs = list_structures("open")

        lines = ["📊 Options weekly scorecard", ""]
        if league:
            for key, s in league.items():
                nm = key.replace("_", " ")
                lines.append(
                    f"{nm}: {s['trades']} closed · {s.get('win_rate_pct') or 0}% "
                    f"winners · total ${s['total_pnl_usd']:+,.0f} (paper)")
        else:
            lines.append("No closed paper trades yet — the record starts "
                         "with the first tracked exit.")
        lines.append(f"Open now: {len(open_straddles)} straddle(s), "
                     f"{len(open_structs)} structure(s).")
        if rc["symbols_covered"]:
            lines.append(
                f"Evidence base: {rc['events_priced']} historical earnings "
                f"events across {rc['symbols_covered']} stocks"
                + (f" · qualifying trades won {rc['qualifying_win_rate_pct']}%"
                   f" (avg {rc['qualifying_avg_pnl_pct']:+.1f}%)"
                   if rc.get("qualifying_win_rate_pct") is not None else "")
                + ".")
        lines.append("")
        lines.append("Everything paper unless you traded it — full detail on "
                     "the League page.")
        await _telegram().send_message("\n".join(lines), kind="options_weekly")
        _last_runs["options_weekly"] = {"at": datetime.utcnow().isoformat()}
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler: options weekly scorecard failed: %s", e)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def is_running() -> bool:
    return _scheduler is not None and _scheduler.running


# ---- Signal Desk (24/7 news-driven paper signals) — additive jobs ---------- #
# Paper only. Each job swallows its own errors so the desk can never disturb
# the rest of the platform, and each is a no-op until the local model (DGX)
# is configured and the desk is enabled.

async def _job_desk_news() -> None:
    try:
        from .desk import engine as desk_engine
        res = await desk_engine.news_cycle()
        _last_runs["desk_news"] = {"at": datetime.utcnow().isoformat(), **{
            k: res.get(k) for k in ("new", "to_triage", "flagged", "skipped", "error", "secs")
            if res.get(k) is not None}}
    except Exception as e:  # noqa: BLE001
        log.warning("scheduler: desk news cycle failed: %s", e)


async def _job_desk_mark() -> None:
    try:
        from .desk import engine as desk_engine
        await desk_engine.mark_cycle()
    except Exception as e:  # noqa: BLE001
        log.warning("scheduler: desk mark cycle failed: %s", e)


async def _job_desk_universe() -> None:
    try:
        from .desk import config as desk_config
        from .desk import engine as desk_engine
        from .llm import local_llm
        if not desk_config.get("desk_enabled") or not local_llm.is_configured():
            return
        res = await desk_engine.daily_maintenance()
        _last_runs["desk_universe"] = {"at": datetime.utcnow().isoformat(), **res}
    except Exception as e:  # noqa: BLE001
        log.warning("scheduler: desk universe refresh failed: %s", e)


def start_scheduler(force: bool = False) -> None:
    """Start the scheduler. Idempotent. Reads schedule from live settings.

    If `force` is True, ignores the enable flag — used by the UI "start" button.
    Otherwise honors live_settings.get_scheduler_enabled() (env default override).
    """
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return
    if not force and not live_settings.get_scheduler_enabled():
        log.info("scheduler: enable_scheduler=false — staying disabled")
        return

    tz_name = live_settings.get_scheduler_timezone()
    morn_h = live_settings.get_morning_hour()
    morn_m = live_settings.get_morning_minute()
    eve_h = live_settings.get_evening_hour()
    eve_m = live_settings.get_evening_minute()

    tz = ZoneInfo(tz_name)
    sched = AsyncIOScheduler(timezone=tz)
    sched.add_job(
        _job_morning_cycle,
        CronTrigger(hour=morn_h, minute=morn_m,
                    day_of_week="mon-fri", timezone=tz),
        id="morning_cycle",
        name="Morning cycle",
        replace_existing=True,
    )
    sched.add_job(
        _job_evening_watchlist,
        CronTrigger(hour=eve_h, minute=eve_m,
                    day_of_week="mon-fri", timezone=tz),
        id="evening_cycle",
        name="Evening cycle (watchlist + quant)",
        replace_existing=True,
    )
    sched.add_job(
        _job_auto_trade_reconcile,
        IntervalTrigger(minutes=1, timezone=tz),
        id="auto_trade_reconcile",
        name="Auto Trade: reconcile orders and Strategy 4 exits",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=30,
    )
    sched.add_job(
        _job_auto_trade_premarket,
        CronTrigger(hour="3-9", minute="*/1", day_of_week="mon-fri",
                    timezone=ZoneInfo("America/New_York")),
        id="auto_trade_premarket",
        name="Auto Trade: Strategy 4 premarket scan",
        replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=60,
    )
    sched.add_job(
        _job_auto_trade_daily_report,
        CronTrigger(hour=10, minute=0, timezone=ZoneInfo("Asia/Kolkata")),
        id="auto_trade_daily_report",
        name="Auto Trade: 10:00 IST Alpaca account report",
        replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=120,
    )
    sched.add_job(
        _job_auto_trade_entries,
        IntervalTrigger(minutes=1, timezone=tz),
        id="auto_trade_entries",
        name="Auto Trade: guarded Strategy 4 entries",
        replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=30,
    )
    sched.add_job(
        _job_auto_trade_calendar,
        CronTrigger(hour=7, minute=0, day_of_week="mon-fri", timezone=ZoneInfo("America/New_York")),
        id="auto_trade_calendar", name="Auto Trade: market calendar refresh",
        replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300,
    )
    sched.add_job(
        _job_auto_trade_end_session,
        CronTrigger(hour=16, minute=15, day_of_week="mon-fri", timezone=ZoneInfo("America/New_York")),
        id="auto_trade_end_session", name="Auto Trade: end-session reconciliation",
        replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300,
    )
    # Weekly Performance Review — Friday after the evening cycle
    sched.add_job(
        _job_weekly_review,
        CronTrigger(hour=17, minute=0,
                    day_of_week="fri", timezone=tz),
        id="weekly_review",
        name="Weekly performance review (Friday)",
        replace_existing=True,
    )
    # ---- Options module (earnings straddles) — additive jobs ----
    sched.add_job(
        _job_options_scan,
        CronTrigger(hour=16, minute=45, day_of_week="mon-fri", timezone=tz),
        id="options_scan",
        name="Options: earnings-straddle scan",
        replace_existing=True,
    )
    sched.add_job(
        _job_options_morning,
        CronTrigger(hour=9, minute=15, day_of_week="mon-fri", timezone=tz),
        id="options_morning",
        name="Options: mark positions + exit-day alerts",
        replace_existing=True,
    )
    sched.add_job(
        _job_pool_b_refresh,
        CronTrigger(hour=8, minute=10, day_of_week="mon", timezone=tz),
        id="pool_b_refresh",
        name="Options: weekly Pool B liquidity re-qualification",
        replace_existing=True,
    )
    sched.add_job(
        _job_strategy_board,
        CronTrigger(hour=17, minute=5, day_of_week="mon-fri", timezone=tz),
        id="strategy_board",
        name="Options: evening Strategy Board build",
        replace_existing=True,
    )
    sched.add_job(
        _job_report_card_sweep,
        CronTrigger(hour=3, minute=30, day_of_week="tue-sat", timezone=tz),
        id="report_card_sweep",
        name="Options: overnight Report Card coverage batch",
        replace_existing=True,
    )
    sched.add_job(
        _job_options_weekly,
        CronTrigger(hour=16, minute=30, day_of_week="fri", timezone=tz),
        id="options_weekly",
        name="Options: Friday scorecard",
        replace_existing=True,
    )
    sched.add_job(
        _job_mark_structures,
        CronTrigger(hour=9, minute=20, day_of_week="mon-fri", timezone=tz),
        id="mark_structures",
        name="Options: mark multi-leg structures",
        replace_existing=True,
    )
    sched.add_job(
        _job_options_final_alert,
        CronTrigger(hour=14, minute=45, day_of_week="mon-fri", timezone=tz),
        id="options_final_alert",
        name="Options: final exit warning",
        replace_existing=True,
    )
    # ---- Signal Desk — runs around the clock, every day ----
    et = ZoneInfo("America/New_York")
    sched.add_job(
        _job_desk_news, IntervalTrigger(minutes=2, timezone=tz),
        id="desk_news", name="Signal Desk: news watch (24/7)",
        replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=60,
    )
    sched.add_job(
        _job_desk_mark, IntervalTrigger(minutes=1, timezone=tz),
        id="desk_mark", name="Signal Desk: fill waiting signals + apply exit rules",
        replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=30,
    )
    sched.add_job(
        _job_desk_universe, CronTrigger(hour=7, minute=5, timezone=et),
        id="desk_universe", name="Signal Desk: morning watch-list re-rank",
        replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=600,
    )
    sched.start()
    _scheduler = sched
    log.info(
        "scheduler: started (tz=%s, morning %02d:%02d, evening %02d:%02d)",
        tz_name, morn_h, morn_m, eve_h, eve_m,
    )


def restart_scheduler() -> None:
    """Rebuild the scheduler from current settings. Used after edits."""
    stop_scheduler()
    start_scheduler(force=True)


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None
    log.info("scheduler: stopped")


def get_status() -> dict[str, Any]:
    """Snapshot for the UI — reads live settings."""
    info: dict[str, Any] = {
        "enabled_in_config": live_settings.get_scheduler_enabled(),
        "running": is_running(),
        "timezone": live_settings.get_scheduler_timezone(),
        "morning_cron": f"{live_settings.get_morning_hour():02d}:{live_settings.get_morning_minute():02d} mon-fri",
        "evening_cron": f"{live_settings.get_evening_hour():02d}:{live_settings.get_evening_minute():02d} mon-fri",
        "evening_gap_secs": live_settings.get_evening_gap_secs(),
        "last_runs": dict(_last_runs),
        "jobs": [],
    }
    if _scheduler is not None and _scheduler.running:
        for job in _scheduler.get_jobs():
            info["jobs"].append({
                "id": job.id,
                "name": job.name,
                "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                "trigger": str(job.trigger),
            })
    return info


async def trigger_morning_now() -> str:
    """Manually fire the morning cycle (returns the job_id)."""
    from api.ai_jobs import morning_job_manager
    job_id = morning_job_manager.submit()
    _last_runs["morning_cycle"] = {
        "at": datetime.utcnow().isoformat(),
        "job_id": job_id,
        "manual": True,
    }
    return job_id


async def trigger_evening_now() -> dict[str, Any]:
    """Manually fire the evening cycle (watchlist + quant). Returns summary."""
    # Re-use the same code path the scheduler uses
    await _job_evening_watchlist()
    summary = dict(_last_runs.get("evening_cycle") or {})
    summary["manual"] = True
    return summary


async def trigger_weekly_now() -> dict[str, Any]:
    """Manually fire the Friday weekly review."""
    from .pipeline_weekly import run_weekly_cycle
    report = await run_weekly_cycle()
    summary = {
        "at": datetime.utcnow().isoformat(),
        "manual": True,
        "grade": report.weekly_grade if report else None,
        "had_activity": report is not None,
    }
    _last_runs["weekly_review"] = summary
    return summary


async def trigger_quant_scan_now() -> list[dict[str, Any]]:
    """Run the quant scanner and return today's candidates (don't submit)."""
    candidates = await _quant_candidates_or_empty()
    return [c.model_dump() for c in candidates]
