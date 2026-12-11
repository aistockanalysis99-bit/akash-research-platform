"""FastAPI backend.

Endpoints:
  POST   /data/refresh            -- background refresh
  GET    /data/status             -- cache freshness per cached file
  GET    /universe/{name}         -- ticker list
  GET    /universes               -- list available universes
  POST   /backtest/run            -- launch backtest, returns run_id
  GET    /backtest/{run_id}       -- run summary + metrics
  GET    /backtest/{run_id}/equity
  GET    /backtest/{run_id}/trades
  GET    /backtest/{run_id}/per-symbol
  GET    /backtest/{run_id}/progress
  GET    /backtest/{run_id}/trades.csv  -- CSV export
  GET    /runs                    -- list runs
  DELETE /runs/{run_id}
  POST   /params/save
  GET    /params
  GET    /params/{name}
  DELETE /params/{name}
  POST   /compare
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import threading
import uuid

import os

from api.auth.auth import authenticate_user, get_users
from api.auth.security import create_access_token, decode_access_token

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Body, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from engine.config import API_HOST, API_PORT, load_auto_trade_config
from engine.core.types import BacktestConfig, StrategyParams
from engine.data.cache import list_cached, refresh_universe
from engine.data.universe import get_universe, list_universes
from engine.db import repo
from engine.db.schema import init_db
from engine.logging_setup import get_logger

from .ai_jobs import (
    ai_job_manager,
    list_decisions_on_disk,
    list_morning_dates,
    morning_job_manager,
    read_decision_files,
    read_morning_files,
)
from .jobs import job_manager
from api.simulator_router import router as simulator_router
from api.desk_router import router as desk_router

from engine.live import memory as live_memory
from engine.live import profiles as live_profiles
from engine.live import scheduler as live_scheduler
from engine.live import settings as live_settings
from engine.live import watchlist as wl
from engine.live.portfolio import VirtualPortfolio
from engine.live.telegram import recent_log as telegram_log_rows
from engine.live.telegram import telegram
from engine.live.telegram_polling import (
    start_telegram_polling,
    stop_telegram_polling,
)
from engine.live.auto_trade_readiness import (
    broker_readiness as auto_trade_broker_readiness,
    readiness_snapshot as auto_trade_readiness_snapshot,
    telegram_readiness as probe_auto_trade_telegram_readiness,
)
from engine.live.auto_trade_repo import (
    get_run_bundle as get_auto_trade_run_bundle,
    latest_run_bundle as latest_auto_trade_run_bundle,
)
from engine.live.alpaca import AlpacaPaperClient
from engine.live.auto_trade_outbox import (
    deliver_pending as deliver_auto_trade_notifications,
    enqueue_system_alert,
)
from engine.live.auto_trade_phase4 import (
    broker_snapshot,
    operational_snapshot,
    run_today_workflow,
)
from engine.live.pair_execution import (
    PairExecutionError,
    activate_kill_switch,
    get_control as get_auto_trade_control,
    get_pair as get_auto_trade_pair,
    list_pairs as list_auto_trade_pairs,
    reconcile_all as reconcile_auto_trade_pairs,
    request_pair_exit,
    submit_pair_entry,
    update_control as update_auto_trade_control,
)
from engine.live.strategy_v4_live import (
    DryScanError,
    StrategyV4DryScanner,
    format_dry_scan_telegram,
)
from .schemas import (
    BacktestRequest,
    BacktestRunResponse,
    CompareRequest,
    EquityPointSchema,
    ParameterSetIn,
    ParameterSetOut,
    PerSymbolSchema,
    RefreshRequest,
    RunSummary,
    StrategyParamsSchema,
    TradeSchema,
)

log = get_logger("api.main")

app = FastAPI(
    title="Akash Research Platform — Backtester API",
    version="0.1.0",
    description="Trend-Following Momentum backtesting engine.",
)

_auto_trade_stream_task: asyncio.Task | None = None

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def strip_api_prefix(request, call_next):
    """The React SPA calls everything under /api/*. In production FastAPI
    serves both the API and the SPA, so we transparently strip the /api
    prefix and let the same handlers serve those requests.
    """
    path = request.scope.get("path", "")
    if path == "/api":
        request.scope["path"] = "/"
    elif path.startswith("/api/"):
        request.scope["path"] = path[4:]  # drop the leading '/api'
    return await call_next(request)


@app.on_event("startup")
async def startup() -> None:
    global _auto_trade_stream_task
    init_db()
    log.info("API ready at http://%s:%d", API_HOST, API_PORT)
    try:
        live_scheduler.start_scheduler()
    except Exception as e:  # noqa: BLE001 — scheduler is opt-in, never block startup
        log.warning("scheduler failed to start: %s", e)
    try:
        start_telegram_polling()
    except Exception as e:  # noqa: BLE001 — messaging must never block API startup
        log.warning("telegram polling failed to start: %s", type(e).__name__)
    try:
        auto_config = load_auto_trade_config()
        if auto_config.enabled and auto_config.ready:
            from engine.live.alpaca_trade_stream import consume_trade_updates
            _auto_trade_stream_task = asyncio.create_task(
                consume_trade_updates(config=auto_config),
                name="alpaca-paper-trade-updates",
            )
    except Exception as e:  # stream failure falls back to scheduled REST reconciliation
        log.warning("Alpaca trade stream failed to start: %s", type(e).__name__)


@app.on_event("shutdown")
async def shutdown() -> None:
    global _auto_trade_stream_task
    if _auto_trade_stream_task:
        _auto_trade_stream_task.cancel()
        try:
            await _auto_trade_stream_task
        except asyncio.CancelledError:
            pass
        _auto_trade_stream_task = None
    try:
        await stop_telegram_polling()
    except Exception:  # noqa: BLE001
        pass
    try:
        live_scheduler.stop_scheduler()
    except Exception:  # noqa: BLE001
        pass


# --------------- Point-in-Time Simulator Router ---------------
# strip_api_prefix middleware automatically routes /api/simulator/* to /simulator/*
app.include_router(simulator_router, prefix="/simulator", tags=["simulator"])
app.include_router(desk_router)   # Signal Desk: 24/7 news-driven paper signals


# --------------- Strategy 4 auto-trade Phase 3 paper execution ---------------

def require_auto_trade_admin(
    authorization: str | None = Header(default=None),
) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authentication required")
    claims = decode_access_token(authorization[7:].strip())
    if not claims:
        raise HTTPException(401, "Authentication required")
    email = str(claims.get("email") or "").strip().lower()
    registered_admin = any(
        str(user.get("email") or "").strip().lower() == email
        and str(user.get("role") or "").strip().lower() == "admin"
        for user in get_users()
    )
    if claims.get("role") != "admin" and not registered_admin:
        raise HTTPException(403, "Administrator access required")
    return email or "admin"

@app.get("/auto-trade/readiness")
@app.get("/api/auto-trade/readiness")
async def auto_trade_readiness() -> dict[str, Any]:
    """Redacted local readiness for paper execution."""
    return auto_trade_readiness_snapshot()


@app.get("/auto-trade/readiness/alpaca")
@app.get("/api/auto-trade/readiness/alpaca")
def auto_trade_alpaca_readiness() -> dict[str, Any]:
    """Read-only Alpaca paper account and clock connectivity probe."""
    return auto_trade_broker_readiness()


@app.get("/auto-trade/readiness/telegram")
@app.get("/api/auto-trade/readiness/telegram")
async def auto_trade_telegram_readiness() -> dict[str, Any]:
    """Telegram bot identity probe with token and chat details redacted."""
    return await probe_auto_trade_telegram_readiness()


@app.get("/auto-trade/status")
@app.get("/api/auto-trade/status")
def auto_trade_status(
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    """Phase 4 controls, operational health, performance, and latest scan."""
    snapshot = auto_trade_readiness_snapshot()
    latest = latest_auto_trade_run_bundle()
    limits = snapshot["configuration"]["limits"]
    control = get_auto_trade_control()
    available = bool(
        snapshot["configuration"]["enabled"]
        and snapshot["configuration"]["ready"]
        and control["armed"]
        and not control["kill_switch"]
    )
    return {
        "phase": 4,
        "mode": "paper_execution",
        "trade_submission_available": available,
        "armed": bool(control["armed"]),
        "kill_switch": bool(control["kill_switch"]),
        "control_updated_at": control["updated_at"],
        "premarket_offset_minutes": limits["premarket_minutes"],
        "latest_run": latest,
        "pairs": list_auto_trade_pairs(),
        "telegram_preview": format_dry_scan_telegram(latest) if latest else None,
        "readiness": snapshot,
        "operations": operational_snapshot(),
    }


@app.get("/auto-trade/broker")
@app.get("/api/auto-trade/broker")
def auto_trade_broker_snapshot(
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    try:
        return broker_snapshot(AlpacaPaperClient())
    except Exception as exc:
        log.warning("Alpaca broker snapshot failed: %s", type(exc).__name__)
        raise HTTPException(503, "Alpaca paper account is unavailable") from exc


@app.get("/auto-trade/history")
def auto_trade_history(actor: str = Depends(require_auto_trade_admin)) -> dict[str, Any]:
    from engine.live.pair_history_cache import refresh_history
    try:
        return {"days": refresh_history(), "retention_trading_days": 15}
    except Exception as exc:
        from engine.live.pair_history_cache import cached_history
        return {"days": cached_history(), "retention_trading_days": 15,
                "refresh_error": type(exc).__name__}


@app.get("/auto-trade/pair-chart")
def auto_trade_pair_chart(
    ticker_a: str,
    ticker_b: str,
    cutoff: str,
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    """Load only the requested pair from Alpaca; avoid the full simulator cache."""
    from engine.live.strategy_v4_live import (
        MarketSessionContext, _frame_from_alpaca, _chart_snapshot,
    )
    from engine.simulator_engine import PointInTimeEngine
    try:
        target = datetime.strptime(cutoff, "%Y-%m-%d").date()
        broker = AlpacaPaperClient(timeout=8, max_attempts=1)
        ta, tb = broker._symbol(ticker_a), broker._symbol(ticker_b)
        if ta == tb:
            raise ValueError("Select two different symbols")
        now = datetime.now(timezone.utc)
        if target >= now.date():
            raise ValueError("Chart cutoff must be a completed prior day")
        context = MarketSessionContext(now, target, target, now, now, False)
        frame = _frame_from_alpaca(broker, (ta, tb), context, 90)
        engine = PointInTimeEngine(df=frame, pairs=[{"ticker_a": ta, "ticker_b": tb}])
        setup = engine.calculate_pair_pit(ta, tb, target, lookback_days=90)
        if setup is None:
            raise ValueError("Insufficient aligned daily bars for this pair")
        return _chart_snapshot(frame, setup, target, 90)
    except (ValueError, DryScanError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        log.warning("Alpaca pair chart failed: %s", type(exc).__name__)
        raise HTTPException(503, "Alpaca pair history request failed (" + type(exc).__name__ + "). Check server Alpaca credentials, data access, and connectivity.") from exc


@app.post("/auto-trade/telegram/test")
@app.post("/api/auto-trade/telegram/test")
async def auto_trade_telegram_test(
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, int]:
    bucket = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
    enqueue_system_alert("test", "Auto Trade Telegram test: delivery is working.", bucket)
    return await deliver_auto_trade_notifications()


@app.post("/auto-trade/run-today")
@app.post("/api/auto-trade/run-today")
def auto_trade_run_today(
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    if payload.get("confirm") is not True:
        raise HTTPException(422, "Today's automatic trade run requires confirmation")
    try:
        result = run_today_workflow(AlpacaPaperClient())
        background_tasks.add_task(deliver_auto_trade_notifications)
        return result
    except (DryScanError, PairExecutionError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        log.warning("Manual auto-trade run failed: %s", type(exc).__name__)
        raise HTTPException(503, "Today's automatic trade run failed") from exc


@app.get("/auto-trade/dry-runs/{run_id}")
@app.get("/api/auto-trade/dry-runs/{run_id}")
def auto_trade_dry_run(
    run_id: str,
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    bundle = get_auto_trade_run_bundle(run_id)
    if not bundle:
        raise HTTPException(404, "Dry scan not found")
    return bundle


@app.post("/auto-trade/dry-scan")
@app.post("/api/auto-trade/dry-scan")
def auto_trade_dry_scan(
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    """Run Strategy 4 analysis and persist DRAFT intents without broker writes."""
    try:
        return StrategyV4DryScanner().run()
    except DryScanError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — sanitize credentials/provider details
        log.warning("Strategy 4 dry scan failed: %s", type(exc).__name__)
        raise HTTPException(503, "Strategy 4 dry scan is not ready") from exc


@app.post("/auto-trade/control")
@app.post("/api/auto-trade/control")
def auto_trade_control(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    if payload.get("armed") is True and payload.get("confirm") is not True:
        raise HTTPException(422, "Arming paper execution requires confirmation")
    try:
        return update_auto_trade_control(
            armed=payload.get("armed"),
            kill_switch=payload.get("kill_switch"),
            actor=actor,
        )
    except PairExecutionError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/auto-trade/kill-switch")
@app.post("/api/auto-trade/kill-switch")
def auto_trade_kill_switch(
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    if payload.get("confirm") is not True:
        raise HTTPException(422, "Kill switch confirmation required")
    try:
        broker = AlpacaPaperClient()
    except Exception:  # kill switch must still engage during broker outages
        broker = None
    result = activate_kill_switch(broker, actor)
    background_tasks.add_task(deliver_auto_trade_notifications)
    return result


@app.get("/auto-trade/pairs")
@app.get("/api/auto-trade/pairs")
def auto_trade_pairs(actor: str = Depends(require_auto_trade_admin)) -> list[dict[str, Any]]:
    return list_auto_trade_pairs()


@app.get("/auto-trade/pairs/{pair_trade_id}")
@app.get("/api/auto-trade/pairs/{pair_trade_id}")
def auto_trade_pair(
    pair_trade_id: str,
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    pair = get_auto_trade_pair(pair_trade_id)
    if not pair:
        raise HTTPException(404, "Pair trade not found")
    return pair


@app.post("/auto-trade/pairs/{pair_trade_id}/submit")
@app.post("/api/auto-trade/pairs/{pair_trade_id}/submit")
def auto_trade_submit_pair(
    pair_trade_id: str,
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    if payload.get("confirm") is not True:
        raise HTTPException(422, "Entry submission confirmation required")
    try:
        result = submit_pair_entry(pair_trade_id, AlpacaPaperClient())
        background_tasks.add_task(deliver_auto_trade_notifications)
        return result
    except PairExecutionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/auto-trade/pairs/{pair_trade_id}/exit")
@app.post("/api/auto-trade/pairs/{pair_trade_id}/exit")
def auto_trade_exit_pair(
    pair_trade_id: str,
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, Any]:
    if payload.get("confirm") is not True:
        raise HTTPException(422, "Exit confirmation required")
    try:
        result = request_pair_exit(
            pair_trade_id,
            str(payload.get("reason") or "MANUAL_EXIT")[:50],
            AlpacaPaperClient(),
        )
        background_tasks.add_task(deliver_auto_trade_notifications)
        return result
    except PairExecutionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/auto-trade/reconcile")
@app.post("/api/auto-trade/reconcile")
def auto_trade_reconcile(
    background_tasks: BackgroundTasks,
    actor: str = Depends(require_auto_trade_admin),
) -> list[dict[str, Any]]:
    result = reconcile_auto_trade_pairs(AlpacaPaperClient())
    background_tasks.add_task(deliver_auto_trade_notifications)
    return result


@app.post("/auto-trade/notifications/deliver")
@app.post("/api/auto-trade/notifications/deliver")
async def auto_trade_deliver_notifications(
    actor: str = Depends(require_auto_trade_admin),
) -> dict[str, int]:
    return await deliver_auto_trade_notifications()


# --------------- Universe ---------------

@app.get("/universes")
async def get_universes() -> list[str]:
    return list_universes()


@app.get("/universe/{name}")
async def get_universe_endpoint(name: str) -> dict[str, Any]:
    try:
        symbols = get_universe(name)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"name": name, "symbols": symbols, "count": len(symbols)}


# --------------- Data refresh / status ---------------

@app.post("/data/refresh")
async def refresh_data(req: RefreshRequest, bg: BackgroundTasks) -> dict[str, Any]:
    if req.symbols:
        symbols = req.symbols
        label = "custom"
    elif req.universe:
        try:
            symbols = get_universe(req.universe)
            label = req.universe
        except ValueError as e:
            raise HTTPException(400, str(e))
    else:
        raise HTTPException(400, "Either symbols or universe required.")

    job_id = str(uuid.uuid4())
    refresh_state[job_id] = {
        "status": "running",
        "done": 0,
        "total": len(symbols),
        "current_symbol": "",
        "label": label,
        "timeframe": req.timeframe,
        "started_at": datetime.utcnow().isoformat(),
    }

    def run_refresh() -> None:
        def progress(done: int, total: int, sym: str) -> None:
            refresh_state[job_id].update({"done": done, "total": total, "current_symbol": sym})

        try:
            asyncio.run(refresh_universe(
                symbols=symbols,
                timeframe=req.timeframe,
                years_back=req.years,
                incremental=not req.full,
                progress_cb=progress,
            ))
            refresh_state[job_id]["status"] = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("Refresh failed")
            refresh_state[job_id].update({"status": "failed", "error": str(e)})

    threading.Thread(target=run_refresh, daemon=True).start()
    return {"job_id": job_id, "symbols": len(symbols), "label": label}


refresh_state: dict[str, dict[str, Any]] = {}


@app.get("/data/refresh/{job_id}")
async def get_refresh_status(job_id: str) -> dict[str, Any]:
    s = refresh_state.get(job_id)
    if s is None:
        raise HTTPException(404, "refresh job not found")
    return s


@app.get("/data/status")
async def data_status() -> list[dict[str, Any]]:
    out = []
    for s in list_cached():
        out.append({
            "symbol": s.symbol,
            "timeframe": s.timeframe,
            "bars": s.bars,
            "first_ts": s.first_ts.isoformat() if s.first_ts else None,
            "last_ts": s.last_ts.isoformat() if s.last_ts else None,
        })
    return out


# --------------- Backtest ---------------

@app.post("/backtest/run", response_model=BacktestRunResponse)
async def run_backtest_endpoint(req: BacktestRequest) -> BacktestRunResponse:
    # Resolve universe
    if req.custom_symbols:
        symbols = req.custom_symbols
        universe_label = "custom"
    else:
        try:
            symbols = get_universe(req.universe)
            universe_label = req.universe
        except ValueError as e:
            raise HTTPException(400, str(e))

    # Build config
    params = StrategyParams(**req.params.model_dump())
    config = BacktestConfig(
        universe=symbols,
        start_date=req.start_date,
        end_date=req.end_date,
        timeframe=req.timeframe,
        initial_capital=req.initial_capital,
        params=params,
        run_name=req.run_name,
        universe_name=universe_label,
    )
    run_id = str(uuid.uuid4())
    run_name = req.run_name or _auto_run_name(config)
    job_manager.submit_backtest(run_id, run_name, config)
    return BacktestRunResponse(run_id=run_id, name=run_name, status="running", progress=0.0)


@app.get("/backtest/{run_id}")
async def get_backtest(run_id: str) -> Any:
    # If route is a known frontend SPA sub-path, serve the SPA index.html
    if run_id in (
        "dashboard",
        "strategy-v1",
        "strategy-1",
        "strategy-v2",
        "strategy-2",
        "strategy-v3",
        "strategy-3",
        "strategy-v4",
        "strategy-4",
        "compare-strategies",
        "compare",
    ):
        from pathlib import Path
        from fastapi.responses import FileResponse
        idx = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
        if idx.exists():
            return FileResponse(idx)

    row = repo.get_run(run_id)
    if not row:
        raise HTTPException(404, "run not found")
    return RunSummary(
        id=row["id"],
        name=row.get("name"),
        status=row.get("status", ""),
        progress=row.get("progress", 0.0) or 0.0,
        progress_msg=row.get("progress_msg"),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        timeframe=row.get("timeframe", ""),
        universe_name=row.get("universe_name"),
        initial_capital=row.get("initial_capital", 0.0) or 0.0,
        metrics=row.get("metrics", {}) or {},
        error_message=row.get("error_message"),
    )


@app.get("/backtest/{run_id}/progress")
async def get_progress(run_id: str) -> dict[str, Any]:
    p = job_manager.get_progress(run_id)
    row = repo.get_run(run_id)
    return {
        "run_id": run_id,
        "progress": p.get("progress", 0.0),
        "msg": p.get("msg", ""),
        "status": (row or {}).get("status", "unknown"),
    }


@app.get("/backtest/{run_id}/equity", response_model=list[EquityPointSchema])
async def get_equity(run_id: str) -> list[EquityPointSchema]:
    rows = repo.get_equity_curve(run_id)
    return [EquityPointSchema(**r) for r in rows]


@app.get("/backtest/{run_id}/trades", response_model=list[TradeSchema])
async def get_trades(
    run_id: str,
    symbol: Optional[str] = None,
    exit_reason: Optional[str] = None,
    limit: int = Query(5000, le=20000),
    offset: int = 0,
) -> list[TradeSchema]:
    rows = repo.get_trades(run_id, symbol=symbol, exit_reason=exit_reason, limit=limit, offset=offset)
    return [TradeSchema(**r) for r in rows]


@app.get("/backtest/{run_id}/trades.csv")
async def get_trades_csv(run_id: str) -> StreamingResponse:
    rows = repo.get_trades(run_id, limit=100000)
    if not rows:
        raise HTTPException(404, "no trades")
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="trades_{run_id}.csv"'},
    )


@app.get("/backtest/{run_id}/per-symbol", response_model=list[PerSymbolSchema])
async def get_per_symbol(run_id: str) -> list[PerSymbolSchema]:
    rows = repo.get_per_symbol_stats(run_id)
    return [PerSymbolSchema(**r) for r in rows]


@app.get("/runs", response_model=list[RunSummary])
async def list_runs(limit: int = 200, offset: int = 0) -> list[RunSummary]:
    rows = repo.list_runs(limit=limit, offset=offset)
    return [
        RunSummary(
            id=r["id"],
            name=r.get("name"),
            status=r.get("status", ""),
            progress=r.get("progress", 0.0) or 0.0,
            progress_msg=r.get("progress_msg"),
            started_at=r.get("started_at"),
            finished_at=r.get("finished_at"),
            timeframe=r.get("timeframe", ""),
            universe_name=r.get("universe_name"),
            initial_capital=r.get("initial_capital", 0.0) or 0.0,
            metrics=r.get("metrics", {}) or {},
            error_message=r.get("error_message"),
        )
        for r in rows
    ]


@app.delete("/runs/{run_id}")
async def delete_run(run_id: str) -> dict[str, bool]:
    ok = repo.delete_run(run_id)
    if not ok:
        raise HTTPException(404, "run not found")
    return {"deleted": True}


# --------------- Parameter sets ---------------

@app.post("/params/save", response_model=ParameterSetOut)
async def save_param_set(p: ParameterSetIn) -> ParameterSetOut:
    params = StrategyParams(**p.params.model_dump())
    repo.save_parameter_set(p.name, params)
    sets = repo.list_parameter_sets()
    found = next((s for s in sets if s["name"] == p.name), None)
    if not found:
        raise HTTPException(500, "save failed")
    return ParameterSetOut(
        id=found["id"], name=found["name"],
        params=StrategyParamsSchema(**found["params"]),
        created_at=found["created_at"],
    )


@app.get("/params", response_model=list[ParameterSetOut])
async def list_params() -> list[ParameterSetOut]:
    sets = repo.list_parameter_sets()
    return [
        ParameterSetOut(
            id=s["id"], name=s["name"],
            params=StrategyParamsSchema(**s["params"]),
            created_at=s["created_at"],
        )
        for s in sets
    ]


@app.get("/params/{name}", response_model=ParameterSetOut)
async def get_param_set(name: str) -> ParameterSetOut:
    p = repo.get_parameter_set(name)
    if not p:
        raise HTTPException(404, "not found")
    sets = repo.list_parameter_sets()
    found = next((s for s in sets if s["name"] == name), None)
    return ParameterSetOut(
        id=found["id"], name=found["name"],
        params=StrategyParamsSchema(**found["params"]),
        created_at=found["created_at"],
    )


@app.delete("/params/{name}")
async def delete_param_set(name: str) -> dict[str, bool]:
    ok = repo.delete_parameter_set(name)
    if not ok:
        raise HTTPException(404, "not found")
    return {"deleted": True}


# --------------- Compare ---------------

@app.post("/compare")
async def compare(req: CompareRequest) -> dict[str, Any]:
    if not req.run_ids or len(req.run_ids) < 2:
        raise HTTPException(400, "Need at least 2 run_ids")
    if len(req.run_ids) > 5:
        raise HTTPException(400, "Max 5 runs per comparison")
    out = []
    for rid in req.run_ids:
        row = repo.get_run(rid)
        if not row:
            continue
        eq = repo.get_equity_curve(rid)
        out.append({
            "run_id": rid,
            "name": row.get("name"),
            "metrics": row.get("metrics", {}),
            "equity": eq,
        })
    return {"runs": out}


# --------------- AI Pipeline ---------------


@app.post("/ai/analyze")
async def ai_analyze(payload: dict[str, Any]) -> dict[str, str]:
    """Kick off a full 6-agent pipeline run for a symbol."""
    symbol = (payload.get("symbol") or "").strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol required")
    source = payload.get("source", "manual")
    if source not in ("manual", "quant", "external"):
        raise HTTPException(400, "source must be one of: manual, quant, external")
    notes = payload.get("notes") or None
    job_id = ai_job_manager.submit(symbol, source, notes)
    return {"job_id": job_id, "symbol": symbol, "status": "queued"}


@app.get("/ai/analyze/{job_id}")
async def ai_get_job(job_id: str) -> dict[str, Any]:
    j = ai_job_manager.get(job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    return j


@app.get("/ai/jobs")
async def ai_list_jobs() -> list[dict[str, Any]]:
    return ai_job_manager.list()


@app.get("/ai/decisions")
async def ai_list_decisions() -> list[dict[str, Any]]:
    """List every (symbol, date) folder under AI_RESEARCH_DIR."""
    return list_decisions_on_disk()


@app.get("/ai/decisions/{symbol}/{date_iso}")
async def ai_get_decision(symbol: str, date_iso: str) -> dict[str, str]:
    """Return all markdown stages for one (symbol, date)."""
    try:
        return read_decision_files(symbol, date_iso)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get("/ai/decisions/{symbol}/{date_iso}/scorecards")
async def ai_get_scorecards(symbol: str, date_iso: str) -> list[dict[str, Any]]:
    """Per-agent scorecards parsed from _raw.json — for the dashboard.

    Returns one entry per agent with the agent name, a numerical score,
    a one-line summary, a stage label, and the markdown stage file the
    decision-detail page can navigate to.
    """
    from engine.config import AI_RESEARCH_DIR
    raw_path = AI_RESEARCH_DIR / symbol.upper() / date_iso / "_raw.json"
    if not raw_path.exists():
        raise HTTPException(404, f"No raw state for {symbol} on {date_iso}")
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise HTTPException(500, f"raw.json corrupt: {e}")

    cards: list[dict[str, Any]] = []

    def add(name: str, emoji: str, label: str, score_label: str,
             score_value: Any, summary: str, stage: str) -> None:
        cards.append({
            "name": name,
            "emoji": emoji,
            "label": label,
            "score_label": score_label,
            "score_value": score_value,
            # Full summary — the agents already cap these at ~1000 chars in
            # their schemas. Do NOT truncate here (was cutting mid-sentence).
            "summary": (summary or "").strip(),
            "stage": stage,
        })

    fund = raw.get("fundamental") or {}
    if fund:
        add("fundamental", "📊", "Fundamental Analyst",
            "score", fund.get("fundamental_score"),
            fund.get("summary"), "fundamental")

    news = raw.get("news") or {}
    if news:
        add("news", "📰", "News Analyst",
            "risk", news.get("news_risk_score"),
            news.get("summary"), "news")

    tech = raw.get("technical") or {}
    if tech:
        add("technical", "📈", "Technical Analyst",
            "strength", tech.get("technical_strength"),
            tech.get("summary"), "technical")

    inst = raw.get("institutional_flow") or {}
    if inst:
        add("institutional_flow", "🏦", "Institutional Flow",
            "smart $", inst.get("smart_money_score"),
            inst.get("summary"), "institutional_flow")

    opts = raw.get("options_structure") or {}
    if opts:
        add("options_structure", "📉", "Options Structure",
            "dealer", opts.get("dealer_positioning"),
            opts.get("summary"), "options_structure")

    macro = raw.get("macro_regime") or {}
    if macro:
        add("macro_regime", "🌐", "Macro Regime",
            "risk", macro.get("regime_risk_score"),
            macro.get("summary"), "macro_regime")

    bull = raw.get("bull") or {}
    if bull:
        # Single strongest argument — concise + complete for the tile.
        # The full 4-pillar case is in the expandable report below.
        add("bull", "🟢", "Bull Researcher",
            "conviction", bull.get("conviction_self_rated"),
            bull.get("strongest_point") or bull.get("business_quality"), "bull")

    bear = raw.get("bear") or {}
    if bear:
        add("bear", "🔴", "Bear Researcher",
            "conviction", bear.get("conviction_self_rated"),
            bear.get("strongest_point") or bear.get("biggest_weakness"), "bear")

    judge = raw.get("judge") or {}
    if judge:
        add("judge", "⚖️", "Debate Judge",
            "winner", judge.get("winner"),
            judge.get("synthesis") or judge.get("deciding_factor"), "judge")

    risk = raw.get("risk") or {}
    if risk:
        risk_summary = risk.get("reasoning") or risk.get("deterministic_block_reason")
        if risk.get("rules_triggered"):
            risk_summary = f"Rules: {', '.join(risk['rules_triggered'][:3])} · {risk_summary or ''}"
        add("risk", "🛡️", "Risk Manager",
            "verdict", risk.get("verdict"),
            risk_summary, "risk_manager")

    pm = raw.get("pm") or {}
    if pm:
        pm_summary = pm.get("audit_note") or pm.get("exit_thesis") or ""
        cards.append({
            "name": "pm",
            "emoji": "👔",
            "label": "Portfolio Manager",
            "score_label": "decision",
            "score_value": pm.get("decision"),
            "summary": pm_summary.strip(),
            "stage": "pm",
            # Expose the telegram messages so the frontend can show them.
            "telegram_message": (pm.get("telegram_message") or "").strip(),
            "telegram_portfolio_message": (pm.get("telegram_portfolio_message") or "").strip(),
        })

    return cards


# --------------- Morning Cycle (Path A) ---------------


@app.post("/ai/morning/run")
async def ai_morning_run() -> dict[str, str]:
    job_id = morning_job_manager.submit()
    return {"job_id": job_id, "status": "queued"}


@app.get("/ai/morning/jobs")
async def ai_morning_jobs() -> list[dict[str, Any]]:
    return morning_job_manager.list()


@app.get("/ai/morning/jobs/{job_id}")
async def ai_morning_job(job_id: str) -> dict[str, Any]:
    j = morning_job_manager.get(job_id)
    if j is None:
        raise HTTPException(404, "morning job not found")
    return j


@app.get("/ai/morning/dates")
async def ai_morning_dates() -> list[str]:
    return list_morning_dates()


@app.get("/ai/morning/{date_iso}")
async def ai_morning_files(date_iso: str) -> dict[str, str]:
    files = read_morning_files(date_iso)
    if not files:
        raise HTTPException(404, f"no morning artifacts for {date_iso}")
    return files


# --------------- Virtual Portfolio (Phase 3) ---------------


@app.get("/portfolio/snapshot")
async def portfolio_snapshot() -> dict[str, Any]:
    p = VirtualPortfolio()
    try:
        return p.equity_snapshot()
    finally:
        p.close_conn()


@app.get("/portfolio/open")
async def portfolio_open() -> list[dict[str, Any]]:
    p = VirtualPortfolio()
    try:
        return p.list_open()
    finally:
        p.close_conn()


@app.get("/portfolio/closed")
async def portfolio_closed(limit: int = 200) -> list[dict[str, Any]]:
    p = VirtualPortfolio()
    try:
        return p.list_closed(limit=limit)
    finally:
        p.close_conn()


@app.get("/portfolio/today")
async def portfolio_today() -> list[dict[str, Any]]:
    p = VirtualPortfolio()
    try:
        return p.list_today()
    finally:
        p.close_conn()


@app.post("/portfolio/refresh")
async def portfolio_refresh() -> dict[str, Any]:
    """Re-fetch the latest close price for every open position; update P&L; auto-close stops."""
    p = VirtualPortfolio()
    try:
        summary = await p.refresh_all()
    finally:
        p.close_conn()
    return summary


@app.post("/portfolio/close/{position_id}")
async def portfolio_close(position_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    reason = (payload or {}).get("reason", "manual")
    p = VirtualPortfolio()
    try:
        ok = p.manual_close(position_id, exit_reason=reason)
    finally:
        p.close_conn()
    if not ok:
        raise HTTPException(404, "position not found or already closed")
    return {"closed": True, "position_id": position_id}


@app.post("/portfolio/reopen/{position_id}")
async def portfolio_reopen(position_id: int) -> dict[str, Any]:
    """Undo a close — reopen a closed position and reverse its cash proceeds."""
    p = VirtualPortfolio()
    try:
        ok = p.reopen_position(position_id)
    finally:
        p.close_conn()
    if not ok:
        raise HTTPException(404, "position not found or not closed")
    return {"reopened": True, "position_id": position_id}


@app.post("/portfolio/close-all")
async def portfolio_close_all() -> dict[str, Any]:
    """Close every open position at current last-known price."""
    p = VirtualPortfolio()
    try:
        n = p.close_all(exit_reason="manual_close_all")
    finally:
        p.close_conn()
    return {"closed_count": n}


@app.get("/portfolio/history")
async def portfolio_history(limit: int = 400) -> list[dict[str, Any]]:
    """Daily portfolio value snapshots for the value-over-time chart."""
    p = VirtualPortfolio()
    try:
        hist = p.equity_history(limit=limit)
        # If empty, seed with a snapshot of the current state so the chart
        # isn't blank on first load.
        if not hist:
            p.record_equity_snapshot()
            hist = p.equity_history(limit=limit)
    finally:
        p.close_conn()
    return hist


@app.post("/portfolio/buy")
async def portfolio_buy(payload: dict[str, Any]) -> dict[str, Any]:
    """Manual market-buy: {symbol, amount_usd}. Fetches current price, opens position."""
    symbol = str(payload.get("symbol", "")).upper().strip()
    amount = float(payload.get("amount_usd", 0) or 0)
    if not symbol or amount <= 0:
        raise HTTPException(400, "symbol and positive amount_usd required")

    from engine.live.portfolio import fetch_latest_close
    price = await fetch_latest_close(symbol)
    if price is None or price <= 0:
        raise HTTPException(400, f"could not fetch a price for {symbol}")

    p = VirtualPortfolio()
    try:
        max_pos = live_settings.get_max_positions()
        if len(p.list_open()) >= max_pos and not p.has_open_for_symbol(symbol):
            raise HTTPException(
                400,
                f"Portfolio is at its {max_pos}-position maximum. "
                f"Raise the limit in Settings or remove a position first.",
            )
        pos_id = p.create_manual(symbol, amount, price)
    finally:
        p.close_conn()
    if pos_id is None:
        raise HTTPException(400, f"{symbol} is already held or the buy was rejected")
    return {"position_id": pos_id, "symbol": symbol, "price": price,
            "units": round(amount / price, 4)}


@app.get("/portfolio/quote/{symbol}")
async def portfolio_quote(symbol: str) -> dict[str, Any]:
    """Live quote + company name for the position-entry form (validate ticker,
    auto-fill current price)."""
    symbol = symbol.upper().strip()
    if not symbol:
        raise HTTPException(400, "symbol required")
    from engine.data.fmp_client import FMPClient
    from engine.live.data.fmp_research import FMPResearchClient
    name = None
    sector = None
    price = None
    try:
        async with FMPClient() as fmp:
            research = FMPResearchClient(fmp)
            prof = await research.fetch_profile(symbol)
            data = prof.data or {}
            name = data.get("companyName")
            sector = data.get("sector")
            price = data.get("price")
            if price is None:
                df = await fmp.fetch_daily(symbol)
                if df is not None and not df.empty:
                    price = float(df["close"].iloc[-1])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"no quote for {symbol}: {str(e)[:120]}")
    if not price or price <= 0:
        raise HTTPException(404, f"no price found for {symbol}")
    return {"symbol": symbol, "name": name, "sector": sector, "price": float(price)}


@app.get("/quote/{symbol}/bars")
async def quote_bars(symbol: str, days: int = 130) -> list[dict[str, Any]]:
    """Recent daily closes for any symbol — powers the decision PDF price chart."""
    symbol = symbol.upper().strip()
    if not symbol:
        raise HTTPException(400, "symbol required")
    from engine.data.fmp_client import FMPClient
    try:
        async with FMPClient() as fmp:
            df = await fmp.fetch_daily(symbol)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"no bars for {symbol}: {str(e)[:120]}")
    if df is None or df.empty:
        return []
    df = df.tail(max(10, min(int(days), 400)))
    return [
        {"date": str(ts)[:10], "close": round(float(c), 2)}
        for ts, c in zip(df["timestamp"], df["close"])
    ]


@app.post("/portfolio/reset")
async def portfolio_reset(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Wipe ALL positions + equity history and set the cash balance.
    Use before importing a real account for a clean slate.
    """
    payload = payload or {}
    from engine.db.schema import get_connection
    conn = get_connection()
    try:
        n_pos = conn.execute("SELECT COUNT(*) FROM virtual_positions").fetchone()[0]
        conn.execute("DELETE FROM virtual_positions")
        conn.execute("DELETE FROM portfolio_equity_history")
        conn.commit()
    finally:
        conn.close()

    # Accept `cash` (new model) or legacy `initial_capital` as the cash seed.
    cash = payload.get("cash", payload.get("initial_capital"))
    if cash is not None:
        try:
            live_settings.set_cash_balance(float(cash))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"bad cash value: {e}")

    return {
        "reset": True,
        "positions_cleared": int(n_pos),
        "cash": live_settings.get_cash_balance(),
    }


@app.post("/portfolio/cash")
async def portfolio_set_cash(payload: dict[str, Any]) -> dict[str, Any]:
    """Set the editable cash balance without touching positions."""
    if "cash" not in payload:
        raise HTTPException(400, "cash required")
    try:
        live_settings.set_cash_balance(float(payload["cash"]))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"bad cash value: {e}")
    return {"cash": live_settings.get_cash_balance()}


@app.post("/portfolio/import")
async def portfolio_import(payload: dict[str, Any]) -> dict[str, Any]:
    """Bulk-import existing real-account holdings.

    Body: {positions: [{symbol, shares, entry_price, entry_date?}]}
    Fetches a live quote per symbol so current P&L is real. Returns a
    per-row result (added / skipped / error).
    """
    rows = payload.get("positions") or []
    if not isinstance(rows, list) or not rows:
        raise HTTPException(400, "positions[] required")

    stock_syms = {str(r.get("symbol", "")).upper().strip()
                  for r in rows if (r.get("instrument_type") or "stock") != "option"
                  and r.get("symbol")}
    option_rows = [r for r in rows if (r.get("instrument_type") or "stock") == "option"]

    # Stock quotes via FMP (parallel)
    quotes: dict[str, float] = {}
    if stock_syms:
        from engine.data.fmp_client import FMPClient
        async with FMPClient() as fmp:
            async def q(sym: str) -> tuple[str, float | None]:
                try:
                    df = await fmp.fetch_daily(sym)
                    if df is not None and not df.empty:
                        return sym, float(df["close"].iloc[-1])
                except Exception:  # noqa: BLE001
                    pass
                return sym, None
            for sym, price in await asyncio.gather(*[q(s) for s in stock_syms]):
                if price is not None:
                    quotes[sym] = price

    # Option premiums via UW (per contract)
    opt_marks: dict[int, float] = {}  # index in rows -> premium
    if option_rows:
        from engine.live.data.unusual_whales import UnusualWhalesClient, UWError
        try:
            async with UnusualWhalesClient() as uw:
                async def oq(idx: int, r: dict) -> tuple[int, float | None]:
                    try:
                        m = await uw.fetch_option_quote(
                            str(r.get("symbol")), str(r.get("expiry") or ""),
                            float(r.get("strike") or 0), str(r.get("option_type") or "call"),
                        )
                        return idx, m
                    except Exception:  # noqa: BLE001
                        return idx, None
                idx_rows = [(i, r) for i, r in enumerate(rows)
                            if (r.get("instrument_type") or "stock") == "option"]
                for idx, m in await asyncio.gather(*[oq(i, r) for i, r in idx_rows]):
                    if m is not None:
                        opt_marks[idx] = m
        except UWError as e:
            log.warning("UW unavailable for option import marks: %s", e)

    results: list[dict[str, Any]] = []
    p = VirtualPortfolio()
    try:
        max_pos = live_settings.get_max_positions()
        open_count = len(p.list_open())
        for idx, r in enumerate(rows):
            sym = str(r.get("symbol", "")).upper().strip()
            is_opt = (r.get("instrument_type") or "stock") == "option"
            label = sym
            try:
                if open_count >= max_pos:
                    results.append({"symbol": sym or "?", "status": "skipped",
                                    "detail": f"portfolio at its {max_pos}-position max — "
                                              "raise the limit in Settings"})
                    continue
                shares = float(r.get("shares", 0) or 0)
                entry_price = float(r.get("entry_price", 0) or 0)
                entry_date = r.get("entry_date") or None
                if not sym or shares <= 0 or entry_price <= 0:
                    results.append({"symbol": sym or "?", "status": "error",
                                    "detail": "symbol, shares/contracts, entry price required"})
                    continue
                if is_opt:
                    otype = str(r.get("option_type") or "call")
                    strike = float(r.get("strike") or 0)
                    expiry = str(r.get("expiry") or "")
                    label = f"{sym} ${strike:g}{otype[0].upper()} {expiry}"
                    if strike <= 0 or not expiry:
                        results.append({"symbol": label, "status": "error",
                                        "detail": "option needs strike + expiry"})
                        continue
                    pos_id = p.import_position(
                        sym, shares, entry_price, entry_date,
                        current_price=opt_marks.get(idx),
                        instrument_type="option", option_type=otype,
                        strike=strike, expiry=expiry,
                    )
                    mark = opt_marks.get(idx)
                else:
                    pos_id = p.import_position(
                        sym, shares, entry_price, entry_date,
                        current_price=quotes.get(sym),
                    )
                    mark = quotes.get(sym)
                if pos_id is None:
                    results.append({"symbol": label, "status": "skipped",
                                    "detail": "already held or invalid"})
                else:
                    open_count += 1
                    results.append({"symbol": label, "status": "added",
                                    "position_id": pos_id, "price": mark})
            except Exception as e:  # noqa: BLE001
                results.append({"symbol": label or "?", "status": "error", "detail": str(e)[:120]})
        p.record_equity_snapshot()
    finally:
        p.close_conn()

    added = sum(1 for r in results if r["status"] == "added")
    return {"added": added, "total": len(results), "results": results}


@app.get("/portfolio/position/{position_id}")
async def portfolio_position_detail(position_id: int) -> dict[str, Any]:
    """Full detail for one holding: the position, ~90d price bars, and the
    AI decision context (target, conviction, rationale) that opened it.
    """
    p = VirtualPortfolio()
    try:
        pos = p.get(position_id)
    finally:
        p.close_conn()
    if pos is None:
        raise HTTPException(404, "position not found")

    symbol = pos["symbol"]

    # Price bars for the chart
    bars: list[dict[str, Any]] = []
    try:
        from engine.data.fmp_client import FMPClient
        async with FMPClient() as fmp:
            df = await fmp.fetch_daily(symbol)
        if df is not None and not df.empty:
            tail = df.tail(120)
            bars = [
                {"date": str(r["timestamp"])[:10], "close": float(r["close"])}
                for _, r in tail.iterrows()
            ]
    except Exception as e:  # noqa: BLE001
        log.warning("position detail bars failed for %s: %s", symbol, e)

    # AI decision context (if this came from an AI verdict)
    ai: dict[str, Any] | None = None
    dsym = pos.get("decision_symbol")
    ddate = pos.get("decision_date")
    if dsym and ddate:
        from engine.config import AI_RESEARCH_DIR
        raw_path = AI_RESEARCH_DIR / str(dsym).upper() / str(ddate) / "_raw.json"
        if raw_path.exists():
            try:
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                pm = raw.get("pm") or {}
                bull = raw.get("bull") or {}
                rationale = pm.get("investment_rationale") or {}
                ai = {
                    "decision_date": ddate,
                    "verdict": pm.get("decision"),
                    "conviction": pm.get("conviction_score"),
                    "target_6m_usd": bull.get("price_target_6m_usd"),
                    "upside_pct": bull.get("upside_pct"),
                    "why_now": rationale.get("why_now"),
                    "exit_thesis": pm.get("exit_thesis"),
                }
            except Exception:  # noqa: BLE001
                ai = None

    return {"position": pos, "bars": bars, "ai": ai}


@app.post("/portfolio/position/{position_id}/add")
async def portfolio_position_add(position_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Buy more of an existing holding at the latest price."""
    amount = float(payload.get("amount_usd", 0) or 0)
    if amount <= 0:
        raise HTTPException(400, "positive amount_usd required")
    p = VirtualPortfolio()
    try:
        pos = p.get(position_id)
        if pos is None:
            raise HTTPException(404, "position not found")
        from engine.live.portfolio import fetch_latest_close
        price = await fetch_latest_close(pos["symbol"])
        if price is None or price <= 0:
            raise HTTPException(400, "could not fetch price")
        ok = p.add_to_position(position_id, amount, price)
    finally:
        p.close_conn()
    if not ok:
        raise HTTPException(400, "add failed")
    return {"ok": True, "price": price}


@app.post("/portfolio/position/{position_id}/trim")
async def portfolio_position_trim(position_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Sell a fraction (0-1) of a holding at the latest price."""
    fraction = float(payload.get("fraction", 0) or 0)
    if not (0 < fraction <= 1):
        raise HTTPException(400, "fraction must be between 0 and 1")
    p = VirtualPortfolio()
    try:
        pos = p.get(position_id)
        if pos is None:
            raise HTTPException(404, "position not found")
        from engine.live.portfolio import fetch_latest_close
        price = await fetch_latest_close(pos["symbol"])
        if price is None or price <= 0:
            raise HTTPException(400, "could not fetch price")
        ok = p.trim_position(position_id, fraction, price)
    finally:
        p.close_conn()
    if not ok:
        raise HTTPException(400, "trim failed")
    return {"ok": True, "price": price, "fraction": fraction}


# --------------- Watchlist (Phase 4) ---------------


@app.get("/watchlist")
async def watchlist_list() -> list[dict[str, Any]]:
    return wl.list_all()


@app.post("/watchlist")
async def watchlist_add(payload: dict[str, Any]) -> dict[str, Any]:
    sym = (payload.get("symbol") or "").strip().upper()
    if not sym:
        raise HTTPException(400, "symbol required")
    notes = payload.get("notes")
    added = wl.add_symbol(sym, notes)
    return {"symbol": sym, "added": added}


@app.delete("/watchlist/{symbol}")
async def watchlist_remove(symbol: str) -> dict[str, Any]:
    ok = wl.remove_symbol(symbol)
    if not ok:
        raise HTTPException(404, "symbol not in watchlist")
    return {"symbol": symbol.upper(), "removed": True}


@app.post("/watchlist/{symbol}/toggle")
async def watchlist_toggle(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    enabled = bool(payload.get("enabled", True))
    ok = wl.set_enabled(symbol, enabled)
    if not ok:
        raise HTTPException(404, "symbol not in watchlist")
    return {"symbol": symbol.upper(), "enabled": enabled}


# --------------- Scheduler (Phase 4) ---------------


@app.get("/scheduler/status")
async def scheduler_status() -> dict[str, Any]:
    return live_scheduler.get_status()


@app.post("/scheduler/start")
async def scheduler_start() -> dict[str, Any]:
    """Force-start the scheduler (UI button). Persists enable=true."""
    live_settings.set_many({"enable_scheduler": "true"})
    live_scheduler.start_scheduler(force=True)
    return live_scheduler.get_status()


@app.post("/scheduler/stop")
async def scheduler_stop() -> dict[str, Any]:
    """Stop the scheduler. Persists enable=false."""
    live_settings.set_many({"enable_scheduler": "false"})
    live_scheduler.stop_scheduler()
    return live_scheduler.get_status()


@app.post("/scheduler/restart")
async def scheduler_restart() -> dict[str, Any]:
    """Rebuild the scheduler from current settings (after editing times)."""
    live_scheduler.restart_scheduler()
    return live_scheduler.get_status()


@app.post("/scheduler/run/morning")
async def scheduler_run_morning() -> dict[str, Any]:
    job_id = await live_scheduler.trigger_morning_now()
    return {"job_id": job_id, "kind": "morning"}


@app.post("/scheduler/run/evening")
async def scheduler_run_evening() -> dict[str, Any]:
    return await live_scheduler.trigger_evening_now()


@app.post("/scheduler/run/weekly")
async def scheduler_run_weekly() -> dict[str, Any]:
    return await live_scheduler.trigger_weekly_now()


@app.post("/scheduler/quant-scan")
async def scheduler_quant_scan() -> list[dict[str, Any]]:
    """Run the quant scanner and return today's candidates (don't submit)."""
    return await live_scheduler.trigger_quant_scan_now()


# --------------- AI Memory (Phase 4) ---------------


@app.get("/memory/lessons")
async def memory_lessons(limit: int = 100) -> list[dict[str, Any]]:
    return live_memory.list_recent(limit=limit)


@app.get("/memory/pending")
async def memory_pending() -> list[dict[str, Any]]:
    """Closed positions whose Reflector hasn't written a lesson yet."""
    return live_memory.list_pending_reflection()


@app.post("/memory/reflect")
async def memory_reflect() -> dict[str, Any]:
    """Run Reflector on every pending closed position."""
    from engine.live.agents.reflector import reflect_on_position

    pending = live_memory.list_pending_reflection()
    saved = 0
    failed = 0
    for pos in pending:
        try:
            refl = await reflect_on_position(pos)
            if refl is not None:
                live_memory.save_lesson(refl)
                saved += 1
            else:
                failed += 1
        except Exception:  # noqa: BLE001
            failed += 1
    return {"pending": len(pending), "saved": saved, "failed": failed}


# --------------- Weekly review (Phase 4) ---------------


@app.get("/ai/weekly")
async def ai_weekly_list() -> list[str]:
    """List week_end ISO dates that have a weekly review on disk."""
    from engine.config import AI_RESEARCH_DIR
    folder = AI_RESEARCH_DIR / "_weekly"
    if not folder.exists():
        return []
    return sorted(
        (p.name for p in folder.iterdir() if p.is_dir()), reverse=True,
    )


@app.get("/ai/weekly/{date_iso}")
async def ai_weekly_get(date_iso: str) -> dict[str, str]:
    from engine.config import AI_RESEARCH_DIR
    folder = AI_RESEARCH_DIR / "_weekly" / date_iso
    if not folder.exists():
        raise HTTPException(404, f"no weekly review for {date_iso}")
    out: dict[str, str] = {}
    for p in sorted(folder.glob("*.md")):
        out[p.stem] = p.read_text(encoding="utf-8")
    return out


# --------------- Live Settings (Phase 4) ---------------


@app.get("/settings")
async def settings_get() -> dict[str, Any]:
    return live_settings.get_all()


@app.post("/settings")
async def settings_update(payload: dict[str, Any]) -> dict[str, Any]:
    """Bulk update. Unknown keys silently dropped (whitelist enforced).

    If any scheduler-affecting key is updated, the scheduler is rebuilt
    so the new times take effect immediately.
    """
    result = live_settings.set_many(payload)
    scheduler_keys = {
        "scheduler_timezone", "scheduler_morning_hour", "scheduler_morning_minute",
        "scheduler_evening_hour", "scheduler_evening_minute",
        "scheduler_evening_gap_secs", "enable_scheduler",
    }
    if any(k in scheduler_keys for k in result["applied"]):
        if live_settings.get_scheduler_enabled():
            live_scheduler.restart_scheduler()
        else:
            live_scheduler.stop_scheduler()
    return result


# --------------- Model Lab (Compare Mode) ---------------


@app.get("/compare/models")
async def compare_models() -> list[dict[str, Any]]:
    """The models available to test in Compare Mode."""
    from engine.live.compare import MODELS
    return MODELS


@app.post("/compare/run")
async def compare_run(payload: dict[str, Any]) -> dict[str, Any]:
    """Run the same stock analysis through several models, side by side.

    Body: {symbol, models: [keys]}. Returns the shared data bundle + per-model
    structured verdicts + cost/latency.
    """
    symbol = str(payload.get("symbol", "")).upper().strip()
    if not symbol:
        raise HTTPException(400, "symbol required")
    model_keys = payload.get("models") or []
    from engine.config import OPENROUTER_API_KEY
    if not OPENROUTER_API_KEY:
        raise HTTPException(400, "OPENROUTER_API_KEY not configured on the server")
    from engine.live.compare import run_compare
    try:
        return await run_compare(symbol, model_keys)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"compare failed: {str(e)[:200]}")


@app.post("/compare/full")
async def compare_full_start(payload: dict[str, Any]) -> dict[str, Any]:
    """Start a full-pipeline bake-off: run the COMPLETE 11-agent pipeline on
    each model stack (Production + DeepSeek + GLM + Qwen) for one stock.
    Long-running — returns a job_id to poll."""
    symbol = str(payload.get("symbol", "")).upper().strip()
    if not symbol:
        raise HTTPException(400, "symbol required")
    from engine.config import OPENROUTER_API_KEY
    if not OPENROUTER_API_KEY:
        raise HTTPException(400, "OPENROUTER_API_KEY not configured on the server")
    from engine.live.bakeoff import start_bakeoff
    model_keys = payload.get("models") or None
    return {"job_id": start_bakeoff(symbol, model_keys), "symbol": symbol}


@app.get("/compare/stacks")
async def compare_stacks() -> list[dict[str, Any]]:
    """Available pipeline-bake-off stacks + their default selection."""
    from engine.live.bakeoff import list_stacks
    return list_stacks()


@app.get("/compare/history")
async def compare_history(limit: int = 60) -> list[dict[str, Any]]:
    """Past bake-off runs (persisted), newest first."""
    from engine.live.bakeoff import list_bakeoffs
    return list_bakeoffs(limit)


@app.get("/compare/scorecard")
async def compare_scorecard() -> dict[str, Any]:
    """Aggregate model scorecard across all stored bake-off runs."""
    from engine.live.bakeoff import compute_scorecard
    return compute_scorecard()


@app.get("/compare/full/{job_id}")
async def compare_full_status(job_id: str) -> dict[str, Any]:
    from engine.live.bakeoff import get_job
    job = get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job


# --------------- Options module (earnings straddles) ---------------


@app.post("/options/scan")
async def options_scan(payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Run the earnings-straddle scan now. notify=false to skip the digest."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.live.options.scanner import run_scan
    notify = bool((payload or {}).get("notify", False))
    try:
        return await run_scan(notify=notify)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"scan failed: {str(e)[:200]}")


@app.get("/options/candidates")
async def options_candidates() -> list[dict[str, Any]]:
    """Latest scan's candidates (qualified + rejected with reasons)."""
    from engine.live.options.store import latest_candidates
    return latest_candidates()


def _enforce_straddle_sleeve_caps(cand: dict[str, Any], contracts: int) -> None:
    """Options-sleeve caps (0 = OFF) — enforced on EVERY path that opens a
    straddle paper position (scanner track AND board track), kept entirely
    separate from equity cash."""
    from engine.live import settings as live_settings
    from engine.live.options.store import open_sleeve
    sleeve = open_sleeve()
    max_conc = live_settings.get_options_max_concurrent()
    if max_conc and sleeve["count"] >= max_conc:
        raise HTTPException(400, f"options sleeve is at its {max_conc}-position "
                                 f"limit — close one or raise the cap in settings")
    max_cap = live_settings.get_options_max_sleeve_capital()
    add_cost = (cand.get("straddle_cost") or 0) * 100 * contracts
    if max_cap and sleeve["capital"] + add_cost > max_cap:
        raise HTTPException(400, f"tracking this would put the options sleeve at "
                                 f"${sleeve['capital'] + add_cost:,.0f}, over your "
                                 f"${max_cap:,.0f} cap — reduce contracts or raise "
                                 f"the cap in settings")


@app.post("/options/track")
async def options_track(payload: dict[str, Any]) -> dict[str, Any]:
    """Track a scanner candidate as a paper straddle position."""
    candidate_id = int(payload.get("candidate_id") or 0)
    contracts = max(1, int(payload.get("contracts") or 1))
    if not candidate_id:
        raise HTTPException(400, "candidate_id required")
    from engine.live.options.store import get_candidate
    cand = get_candidate(candidate_id)
    if not cand or not cand.get("straddle_cost"):
        raise HTTPException(400, "candidate not found or not priceable")
    _enforce_straddle_sleeve_caps(cand, contracts)
    from engine.live.options.positions import track_candidate
    pos_id = track_candidate(candidate_id, contracts)
    if pos_id is None:
        raise HTTPException(400, "candidate not found or not priceable")
    return {"position_id": pos_id}


@app.get("/options/positions")
async def options_positions(status: Optional[str] = None) -> dict[str, Any]:
    from engine.live.options.store import list_positions, open_sleeve, stats
    return {
        "open": list_positions("open"),
        "closed": list_positions("closed", limit=100) if status != "open" else [],
        "stats": stats(),
        "sleeve": open_sleeve(),
    }


@app.post("/options/positions/refresh")
async def options_positions_refresh() -> dict[str, Any]:
    """Re-mark all open straddles now (no Telegram)."""
    from engine.live.options.positions import mark_open_positions
    try:
        return await mark_open_positions(notify=False)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"refresh failed: {str(e)[:200]}")


@app.get("/options/backtest/{symbol}")
async def options_backtest(symbol: str, refresh: bool = False,
                           entry_days: int = 10) -> dict[str, Any]:
    """Per-ticker historical straddle backtest (Phase 3). Cached; pass
    refresh=true to recompute from live Polygon history."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.live.options.store import load_backtest, save_backtest
    if not refresh:
        cached = load_backtest(symbol)
        # Error / zero-priced rows are transient failures — cache miss.
        if cached and not cached.get("error") \
                and (cached.get("summary") or {}).get("events_priced", 0) > 0:
            return cached
    from engine.live.options.backtest import backtest_symbol
    try:
        result = await backtest_symbol(symbol, entry_days=entry_days)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"backtest failed: {str(e)[:200]}")
    if not result.get("error") \
            and (result.get("summary") or {}).get("events_priced", 0) > 0:
        save_backtest(symbol, entry_days, result)
    else:
        result["transient"] = True
    result["computed_at"] = datetime.utcnow().isoformat()
    return result


@app.post("/options/position/{position_id}/close")
async def options_position_close(position_id: int,
                                 payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    from engine.live.options.positions import close_position
    reason = (payload or {}).get("reason", "manual")
    pos = await close_position(position_id, reason=reason, notify=True)
    if pos is None:
        raise HTTPException(404, "position not found or already closed")
    return pos


# --------------- Options: Strategy Board foundations (Phase 0) ---------------


@app.get("/options/rulebook")
async def options_rulebook() -> dict[str, Any]:
    """The complete strategy rulebook with live parameter values, governance
    rules, Pool B membership, and the realized league table."""
    from engine.live.options.pools import list_pool_b
    from engine.live.options.registry import GOVERNANCE, rulebook
    from engine.live.options.store import league_record as straddle_record
    from engine.live.options.structures import family_stats
    league = family_stats()
    # R1 straddles predate the multi-leg table — merge their record in so the
    # one strategy that IS live can show a realized row.
    straddle = straddle_record()
    if straddle:
        league.setdefault("long_straddle", straddle)
    return {
        "strategies": rulebook(),
        "governance": GOVERNANCE,
        "pool_b": list_pool_b(),
        "league": league,
    }


@app.post("/options/pool-b/refresh")
async def options_pool_b_refresh() -> dict[str, Any]:
    """Re-measure Pool B liquidity now (also runs Mondays 08:10 ET)."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.live.options.pools import refresh_pool_b
    try:
        return await refresh_pool_b()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"pool refresh failed: {str(e)[:200]}")


@app.get("/options/structures")
async def options_structures(status: Optional[str] = None) -> dict[str, Any]:
    """Multi-leg paper structures (condors, spreads, …) + per-family stats."""
    from engine.live.options.structures import family_stats, list_structures
    return {
        "open": list_structures("open"),
        "closed": list_structures("closed", limit=100) if status != "open" else [],
        "league": family_stats(),
    }


@app.post("/options/structures/refresh")
async def options_structures_refresh() -> dict[str, Any]:
    """Re-price all open multi-leg structures now."""
    from engine.live.options.structures import mark_structures
    try:
        return await mark_structures()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"structure refresh failed: {str(e)[:200]}")


@app.post("/options/structure/{position_id}/close")
async def options_structure_close(position_id: int,
                                  payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    from engine.live.options.structures import close_structure
    reason = (payload or {}).get("reason", "manual")
    pos = await close_structure(position_id, reason=reason)
    if pos is None:
        raise HTTPException(404, "structure not found or already closed")
    return pos


# --------------- Options: Strategy Board (Phase 1) ---------------


@app.get("/options/board")
async def options_board() -> dict[str, Any]:
    """Latest Strategy Board — one card per (strategy, symbol) that fired."""
    from engine.live.options.board import get_board
    return get_board()


@app.post("/options/board/refresh")
async def options_board_refresh(payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Rebuild the board from the latest scan now (also runs 17:05 ET)."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.live.options.board import generate_board
    notify = bool((payload or {}).get("notify", False))
    try:
        return await generate_board(notify=notify)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"board build failed: {str(e)[:200]}")


@app.post("/options/board/track")
async def options_board_track(payload: dict[str, Any]) -> dict[str, Any]:
    """Track a board card as a paper position. Straddle cards route to the
    existing straddle tracker; condor cards open a multi-leg structure."""
    card_id = int(payload.get("board_id") or 0)
    # Server-side bound, matching the UI: a fat-fingered or scripted 1,000-lot
    # paper position pollutes the league table just the same.
    contracts = min(100, max(1, int(payload.get("contracts") or 1)))
    if not card_id:
        raise HTTPException(400, "board_id required")
    from engine.live.options.board import get_board, get_card
    card = get_card(card_id)
    if not card:
        raise HTTPException(404, "board card not found")
    # Stale-card replay guard: prices, gates, and earnings checks are only as
    # fresh as the board run that built the card. Old boards stay readable
    # for history but are never trackable.
    latest = get_board().get("board_date")
    if latest and card.get("board_date") != latest:
        raise HTTPException(400, f"this card is from the {card.get('board_date')} "
                                 f"board — rebuild/refresh the board and track "
                                 f"today's card instead")

    if card["strategy_key"] == "long_straddle":
        from engine.live.options.positions import track_candidate
        from engine.live.options.store import get_candidate
        cand = get_candidate(int(card.get("candidate_id") or 0))
        if not cand or not cand.get("straddle_cost"):
            raise HTTPException(400, "candidate no longer trackable — rerun the scan")
        _enforce_straddle_sleeve_caps(cand, contracts)
        pos_id = track_candidate(int(cand["id"]), contracts)
        if pos_id is None:
            raise HTTPException(400, "candidate no longer trackable — rerun the scan")
        return {"position_id": pos_id, "kind": "straddle"}

    if card["strategy_key"] == "iron_condor":
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from engine.live.options.structures import StructureError, create_structure
        legs = [{**l, "qty": int(l.get("qty", 1)) * contracts}
                for l in (card.get("legs") or [])]
        deadline = None
        if card.get("earnings_date"):
            from datetime import date as _date
            ed = _date.fromisoformat(card["earnings_date"])
            deadline = datetime.combine(
                ed + timedelta(days=1), datetime.min.time().replace(hour=10),
                tzinfo=ZoneInfo("America/New_York")).isoformat()
        try:
            pos_id = create_structure(
                "iron_condor", card["symbol"], legs,
                earnings_date=card.get("earnings_date"),
                exit_deadline=deadline,
                notes=f"board {card.get('rules_fired')}")
        except StructureError as e:
            raise HTTPException(400, str(e))
        return {"position_id": pos_id, "kind": "structure"}

    if card["strategy_key"] in ("bull_put_spread", "bear_call_spread"):
        from engine.live.options.structures import StructureError, create_structure
        legs = [{**l, "qty": int(l.get("qty", 1)) * contracts}
                for l in (card.get("legs") or [])]
        try:
            pos_id = create_structure(
                card["strategy_key"], card["symbol"], legs,
                notes=f"board {card.get('rules_fired')}")
        except StructureError as e:
            raise HTTPException(400, str(e))
        return {"position_id": pos_id, "kind": "structure"}

    if card["strategy_key"] in ("cash_secured_put", "covered_call"):
        from engine.live.options.structures import StructureError, create_structure
        legs = [{**l, "qty": int(l.get("qty", 1)) * contracts}
                for l in (card.get("legs") or [])]
        try:
            if card["strategy_key"] == "cash_secured_put":
                pos_id = create_structure(
                    "cash_secured_put", card["symbol"], legs,
                    cash_secured=True,
                    notes=f"board {card.get('rules_fired')}")
            else:
                # capital = backing stock value per share-set (qty × spot);
                # share coverage is re-verified inside the gate itself.
                qty = sum(int(l.get("qty", 1)) for l in legs)
                spot = float(card.get("spot") or 0)
                if spot <= 0:
                    raise HTTPException(400, "card has no spot price")
                pos_id = create_structure(
                    "covered_call", card["symbol"], legs,
                    stock_covered=True, capital_override=qty * spot,
                    notes=f"board {card.get('rules_fired')}")
        except StructureError as e:
            raise HTTPException(400, str(e))
        return {"position_id": pos_id, "kind": "structure"}

    raise HTTPException(400, f"tracking not implemented for "
                             f"{card['strategy_key']}")


# --------------- Options: Returns Engine (Phase 2) ---------------


@app.get("/options/league")
async def options_league() -> dict[str, Any]:
    """The Strategy League Table: realized record per family + open exposure.
    Return axis everywhere: % on capital at risk."""
    from engine.live.options.registry import rulebook
    from engine.live.options.store import league_record, list_positions, open_sleeve
    from engine.live.options.structures import family_stats, list_structures

    realized = family_stats()
    straddle = league_record()
    if straddle:
        realized.setdefault("long_straddle", straddle)
    from engine.live.options.wheel import wheel_league_row
    wheel_row = wheel_league_row()
    if wheel_row:
        realized["wheel"] = wheel_row

    open_structs = list_structures("open")
    open_by_family: dict[str, dict[str, float]] = {}
    for p in open_structs:
        fam = open_by_family.setdefault(p["strategy_key"],
                                        {"count": 0, "capital": 0.0})
        fam["count"] += 1
        fam["capital"] += (p.get("capital_at_risk") or 0) * 100
    sleeve = open_sleeve()
    if sleeve["count"]:
        open_by_family["long_straddle"] = {"count": sleeve["count"],
                                           "capital": sleeve["capital"]}
    else:
        open_by_family.setdefault("long_straddle", {"count": len(list_positions("open")),
                                                    "capital": sleeve["capital"]})

    rows = []
    for strat in rulebook():
        key = strat["key"]
        r = realized.get(key) or {}
        o = open_by_family.get(key) or {"count": 0, "capital": 0.0}
        rows.append({
            "key": key, "name": strat["name"], "status": strat["status"],
            "trades": r.get("trades", 0),
            "win_rate_pct": r.get("win_rate_pct"),
            "avg_return_on_risk_pct": r.get("avg_return_on_risk_pct"),
            "total_pnl_usd": r.get("total_pnl_usd", 0.0),
            "worst_trade_usd": r.get("worst_trade_usd"),
            "open_count": int(o["count"]),
            "open_capital": round(o["capital"], 2),
        })
    return {"rows": rows}


@app.get("/options/report-card")
async def options_report_card() -> dict[str, Any]:
    """Aggregate Layer-2 evidence across every cached straddle backtest."""
    from engine.live.options.report_card import aggregate_report_card
    return aggregate_report_card()


@app.post("/options/report-card/run")
async def options_report_card_run(payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Run a small coverage batch now (nightly job does 20 at 03:30 ET)."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.live.options.report_card import run_report_card_batch
    limit = min(10, max(1, int((payload or {}).get("limit") or 5)))
    try:
        return await run_report_card_batch(limit=limit)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"report card batch failed: {str(e)[:200]}")


@app.get("/options/condor-backtest/{symbol}")
async def options_condor_backtest(symbol: str, refresh: bool = False,
                                  entry_days: int = 5) -> dict[str, Any]:
    """R2's Layer 2: historical condor simulation on real option prices."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.live.options.store import (load_strategy_backtest,
                                           save_strategy_backtest)
    if not refresh:
        cached = load_strategy_backtest("iron_condor", symbol)
        # An error or zero-priced cache row is usually a transient failure
        # (FMP down, Polygon 429 storm) — treat as a miss, never serve forever.
        if cached and not cached.get("error") \
                and (cached.get("summary") or {}).get("events_priced", 0) > 0:
            return cached
    from engine.live.options.condor_backtest import condor_backtest_symbol
    try:
        result = await condor_backtest_symbol(symbol, entry_days=entry_days)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"condor backtest failed: {str(e)[:200]}")
    trustworthy = (not result.get("error")
                   and (result.get("summary") or {}).get("events_priced", 0) > 0)
    if trustworthy:
        save_strategy_backtest("iron_condor", symbol, result)
    else:
        result["transient"] = True
    result["computed_at"] = datetime.utcnow().isoformat()
    return result


# --------------- Options: Pro Desk (Phase 6) ---------------


@app.get("/options/greeks")
async def options_greeks() -> dict[str, Any]:
    """Portfolio-level Greeks across open multi-leg structures (last mark)."""
    from engine.live.options.structures import greeks_rollup
    return greeks_rollup()


@app.get("/options/slippage")
async def options_slippage() -> dict[str, Any]:
    """Paper-mid vs real-fill quality — the live-data upgrade metric."""
    from engine.live.options.structures import slippage_report
    return slippage_report()


@app.post("/options/structure/{position_id}/fill")
async def options_structure_fill(position_id: int,
                                 payload: dict[str, Any]) -> dict[str, Any]:
    """Record the broker's REAL fill (per share-set, signed like entry_value:
    negative = credit received). Slippage vs paper decides the data upgrade."""
    from engine.live.options.structures import get_structure, record_real_fill
    pos = get_structure(position_id)
    if not pos:
        raise HTTPException(404, "structure not found")
    entry = payload.get("real_entry_value")
    exit_ = payload.get("real_exit_value")
    try:
        entry = float(entry) if entry is not None else None
        exit_ = float(exit_) if exit_ is not None else None
    except (TypeError, ValueError):
        raise HTTPException(400, "fill values must be numbers")
    if entry is None and exit_ is None:
        raise HTTPException(400, "provide real_entry_value and/or real_exit_value")
    record_real_fill(position_id, entry=entry, exit_=exit_)
    return get_structure(position_id)


@app.get("/options/target-accuracy")
async def options_target_accuracy() -> dict[str, Any]:
    """How sharp are the AI's price targets, measured on aged decisions —
    the butterfly pilot's gate. Cached for 7 days (expensive to compute)."""
    import json as _json
    from engine.live.settings import _get_raw, _set_raw
    cached = _get_raw("options_target_accuracy_cache")
    if cached:
        try:
            data = _json.loads(cached)
            if (data.get("computed_at") or "") >= \
                    (datetime.utcnow() - timedelta(days=7)).isoformat():
                return data
        except (ValueError, TypeError):
            pass
    from engine.live.options.butterfly import target_accuracy
    result = await target_accuracy()
    result["computed_at"] = datetime.utcnow().isoformat()
    _set_raw("options_target_accuracy_cache", _json.dumps(result))
    return result


@app.get("/options/season-report")
async def options_season_report() -> dict[str, Any]:
    """The season report, generated fresh from the live tables."""
    from engine.live.options.season_report import generate_season_report
    return generate_season_report()


# --------------- Options: Strategy Allocator (Phase 5) ---------------


@app.get("/options/allocator/{symbol}")
async def options_allocator(symbol: str) -> dict[str, Any]:
    """Which structure fits this symbol's current signals, ranked by our own
    realized record (prior order until a family has 5 closed trades)."""
    from engine.live.options.allocator import rank_structures
    from engine.live.options.income import ai_levels, pool_c
    from engine.live.options.store import latest_candidates
    sym = symbol.upper()
    holdings = {h["symbol"]: h["shares"] for h in pool_c()["holdings"]}
    cand = next((c for c in latest_candidates()
                 if c["symbol"].upper() == sym), None)
    ctx = {
        "holding_shares": holdings.get(sym, 0),
        "ai": ai_levels(sym) or {},
        "earnings_days": (cand or {}).get("days_to_earnings"),
        "cheapness": (cand or {}).get("cheapness"),
    }
    return {"symbol": sym, "context": ctx,
            "ranking": rank_structures(sym, ctx)}


# --------------- Options: Wheel (Phase 4) ---------------


@app.get("/options/wheels")
async def options_wheels(active: bool = False) -> dict[str, Any]:
    from engine.live.options.wheel import list_wheels
    return {"wheels": list_wheels(active_only=active)}


@app.post("/options/wheels")
async def options_wheel_start(payload: dict[str, Any]) -> dict[str, Any]:
    from engine.live.options.wheel import WheelError, get_wheel, start_wheel
    symbol = (payload.get("symbol") or "").strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol required")
    qty = min(100, max(1, int(payload.get("qty") or 1)))
    try:
        wid = start_wheel(symbol, qty, notes=payload.get("notes") or "")
    except WheelError as e:
        raise HTTPException(400, str(e))
    return get_wheel(wid)


@app.post("/options/wheels/{wheel_id}/leg")
async def options_wheel_leg(wheel_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    from engine.live.options.wheel import WheelError, get_wheel, open_leg
    try:
        strike = float(payload.get("strike") or 0)
        premium = float(payload.get("premium") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "strike and premium must be numbers")
    try:
        open_leg(wheel_id, (payload.get("kind") or "").lower(),
                 strike, str(payload.get("expiry") or ""), premium,
                 payload.get("qty"))
    except WheelError as e:
        raise HTTPException(400, str(e))
    return get_wheel(wheel_id)


@app.post("/options/wheels/{wheel_id}/leg/{leg_id}/resolve")
async def options_wheel_resolve(wheel_id: int, leg_id: int,
                                payload: dict[str, Any]) -> dict[str, Any]:
    from engine.live.options.wheel import WheelError, resolve_leg
    try:
        return resolve_leg(wheel_id, leg_id,
                           (payload.get("outcome") or "").lower(),
                           payload.get("close_price"))
    except WheelError as e:
        raise HTTPException(400, str(e))


@app.post("/options/wheels/{wheel_id}/abandon")
async def options_wheel_abandon(wheel_id: int,
                                payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    from engine.live.options.wheel import WheelError, abandon_wheel
    exit_price = (payload or {}).get("exit_price")
    if exit_price is not None:
        try:
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            raise HTTPException(400, "exit_price must be a number")
    try:
        return abandon_wheel(wheel_id, exit_price=exit_price)
    except WheelError as e:
        raise HTTPException(400, str(e))


@app.get("/options/wheels/{wheel_id}/suggest")
async def options_wheel_suggest(wheel_id: int) -> dict[str, Any]:
    """Next-action suggestion for the wheel's current state, priced live via
    the income builders with the AI's levels."""
    from engine.config import POLYGON_API_KEY
    if not POLYGON_API_KEY:
        raise HTTPException(400, "POLYGON_API_KEY not configured on the server")
    from engine.data.fmp_client import FMPClient
    from engine.live.data.fmp_research import FMPResearchClient
    from engine.live.options.income import ai_levels, build_covered_call, build_csp
    from engine.live.options.polygon_client import PolygonOptionsClient
    from engine.live.options.wheel import WheelError, get_wheel
    try:
        w = get_wheel(wheel_id)
    except WheelError as e:
        raise HTTPException(404, str(e))
    if w["state"] not in ("CASH", "HOLDING"):
        return {"state": w["state"],
                "suggestion": None,
                "note": "resolve the open leg first — suggestions apply to "
                        "resting states only"}
    lv = ai_levels(w["symbol"]) or {}
    async with FMPClient() as fmp, PolygonOptionsClient() as poly:
        research = FMPResearchClient(fmp)
        bars = await fmp.fetch_daily(w["symbol"])
        if bars is None or bars.empty:
            raise HTTPException(500, "no price data")
        spot = float(bars["close"].iloc[-1])
        if w["state"] == "CASH":
            sug = await build_csp(poly, research, w["symbol"], spot,
                                  float(lv.get("entry") or spot),
                                  lv.get("conviction"))
            kind = "csp"
        else:
            sug = await build_covered_call(poly, research, w["symbol"],
                                           (w["qty"] or 1) * 100, spot,
                                           lv.get("target"))
            kind = "cc"
    return {"state": w["state"], "kind": kind, "suggestion": sug,
            "ai_levels": lv or None}


# --------------- Telegram (Phase 4) ---------------


@app.post("/telegram/test")
async def telegram_test(payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    text = (payload or {}).get("text") or (
        "Akash Research Platform — Telegram test message. "
        "If you can read this, the bot is wired correctly."
    )
    # kind controls ROUTING: options-family kinds (options_*, strategy_board)
    # go to the separate options group when one is configured.
    kind = str((payload or {}).get("kind") or "manual")[:40]
    client = telegram()
    ok = await client.send_message(text, kind=kind)
    return {"sent": ok, "configured": client.enabled, "kind": kind}


@app.get("/telegram/log")
async def telegram_log(limit: int = 50) -> list[dict[str, Any]]:
    return telegram_log_rows(limit=limit)


# --------------- Per-stock Profiles (M17) ---------------


@app.get("/profiles")
async def profiles_list() -> list[dict[str, Any]]:
    """All profiles on disk — compact summary."""
    out: list[dict[str, Any]] = []
    for sym in live_profiles.list_profile_symbols():
        p = live_profiles.load_profile(sym)
        if p is None:
            continue
        out.append({
            "symbol": p.symbol,
            "name": p.name,
            "sector": p.sector,
            "industry": p.industry,
            "priority": p.priority,
            "held": p.held,
            "position_intent": p.position_intent,
            "last_reviewed": p.last_reviewed,
            "auto_built": p.auto_built,
            "bull_pillar_count": len(p.bull_thesis_pillars),
            "bear_pillar_count": len(p.bear_thesis_pillars),
            "red_line_count": len(p.red_lines),
            "n_kpis": len(p.key_kpis),
        })
    return out


@app.get("/profiles/{symbol}")
async def profile_get(symbol: str) -> dict[str, Any]:
    """Full profile (structured fields + long-form body)."""
    p = live_profiles.load_profile(symbol)
    if p is None:
        raise HTTPException(404, f"no profile for {symbol}")
    return p.model_dump(mode="json")


@app.get("/profiles/{symbol}/raw")
async def profile_get_raw(symbol: str) -> dict[str, str]:
    """Raw markdown file content (for editing)."""
    path = live_profiles.profile_path(symbol)
    if not path.exists():
        raise HTTPException(404, f"no profile for {symbol}")
    return {"symbol": symbol.upper(), "content": path.read_text(encoding="utf-8")}


@app.put("/profiles/{symbol}/raw")
async def profile_put_raw(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Overwrite the raw markdown file. Re-parses to validate."""
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(400, "content required")
    path = live_profiles.profile_path(symbol)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    # Validate the new content by reloading
    p = live_profiles.load_profile(symbol)
    if p is None:
        raise HTTPException(400, "saved file is not a valid profile (YAML or schema error)")
    return {"saved": True, "symbol": p.symbol, "name": p.name}


@app.delete("/profiles/{symbol}")
async def profile_delete(symbol: str) -> dict[str, bool]:
    path = live_profiles.profile_path(symbol)
    if not path.exists():
        raise HTTPException(404, f"no profile for {symbol}")
    path.unlink()
    return {"deleted": True}



@app.post("/login")
async def login(payload: dict):
    email = payload.get("email")
    password = payload.get("password")

    user = authenticate_user(email, password)

    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    token = create_access_token(
        {
            "email": user["email"],
            "role": user["role"]
        }
    )

    return {
        "token": token,
        "role": user["role"],
        "email": user["email"]
    }
    
    
@app.post("/auth/google")
async def google_login(payload: dict):
    credential = payload.get("credential")

    if not credential:
        raise HTTPException(status_code=400, detail="Credential missing")

    # Imported lazily: a missing/broken google-auth package must not crash the
    # whole API at import time — only this one endpoint should degrade.
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token
    except ImportError:
        raise HTTPException(status_code=503,
                            detail="Google sign-in not available on the server")

    client_id = os.getenv("GOOGLE_CLIENT_ID")
    if not client_id:
        raise HTTPException(status_code=503,
                            detail="Google sign-in not configured (GOOGLE_CLIENT_ID)")
    try:
        google_user = id_token.verify_oauth2_token(
            credential, google_requests.Request(), client_id)
        email = google_user["email"]
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid Google Token")

    users = get_users()

    role = "guest"

    clean_email = str(email).strip().lower()
    for user in users:
        if str(user.get("email") or "").strip().lower() == clean_email:
            role = user["role"]
            break

    token = create_access_token(
        {
            "email": email,
            "role": role,
        }
    )

    return {
        "token": token,
        "email": email,
        "role": role,
    }



@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


# --------------------------------------------------------------------------- #
# S&P 500 Pair Trading Endpoints
# --------------------------------------------------------------------------- #
from pathlib import Path as _Path

_PAIRS_FILE_LOCATIONS = [
    _Path(__file__).resolve().parent.parent / "sp500_master_pairs.json",
    _Path(__file__).resolve().parent.parent / "data" / "sp500_master_pairs.json",
    _Path(__file__).resolve().parent.parent / "EXTRA" / "data" / "sp500_master_pairs.json",
]

_CACHED_PAIRS_DATA: Optional[dict[str, Any]] = None
_PAIRS_MTIME: float = 0.0

_ELITE_PAIRS_LOCATIONS = [
    _Path(__file__).resolve().parent.parent / "data" / "elite_curated_pairs.json",
    _Path(__file__).resolve().parent.parent / "elite_curated_pairs.json",
    _Path(__file__).resolve().parent.parent / "EXTRA" / "data" / "elite_curated_pairs.json",
]
_CACHED_ELITE_DATA: Optional[dict[str, Any]] = None
_ELITE_MTIME: float = 0.0

_SETUPS_FILE_LOCATIONS = [
    _Path(__file__).resolve().parent.parent / "data" / "active_setups.json",
    _Path(__file__).resolve().parent.parent / "active_setups.json",
    _Path(__file__).resolve().parent.parent / "EXTRA" / "data" / "active_setups.json",
]
_CACHED_SETUPS_DATA: Optional[dict[str, Any]] = None
_SETUPS_MTIME: float = 0.0


def _load_setups_payload() -> dict[str, Any]:
    global _CACHED_SETUPS_DATA, _SETUPS_MTIME

    for candidate in _SETUPS_FILE_LOCATIONS:
        if candidate.exists():
            try:
                mtime = candidate.stat().st_mtime
                if _CACHED_SETUPS_DATA is not None and mtime <= _SETUPS_MTIME:
                    return _CACHED_SETUPS_DATA
                with open(candidate, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    _CACHED_SETUPS_DATA = data
                    _SETUPS_MTIME = mtime
                    return data
            except Exception as e:
                logger = get_logger("api.main")
                logger.warning(f"Failed to read active setups file {candidate}: {e}")

    return {
        "metadata": {
            "description": "Live Pair Trading Divergence Setups (|Z| >= threshold)",
            "z_threshold": 2.0,
            "lookback_days": 90,
            "total_pairs_evaluated": 0,
            "active_setups_count": 0,
        },
        "active_setups": [],
        "all_pairs": [],
    }


def _load_pairs_payload(elite: bool = False) -> dict[str, Any]:
    global _CACHED_PAIRS_DATA, _PAIRS_MTIME, _CACHED_ELITE_DATA, _ELITE_MTIME

    locations = _ELITE_PAIRS_LOCATIONS if elite else _PAIRS_FILE_LOCATIONS
    cached_data = _CACHED_ELITE_DATA if elite else _CACHED_PAIRS_DATA
    last_mtime = _ELITE_MTIME if elite else _PAIRS_MTIME

    for candidate in locations:
        if candidate.exists():
            try:
                mtime = candidate.stat().st_mtime
                if cached_data is not None and mtime <= last_mtime:
                    return cached_data
                with open(candidate, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if elite:
                        _CACHED_ELITE_DATA = data
                        _ELITE_MTIME = mtime
                    else:
                        _CACHED_PAIRS_DATA = data
                        _PAIRS_MTIME = mtime
                    return data
            except Exception as e:
                logger = get_logger()
                logger.warning(f"Failed to read pairs file {candidate}: {e}")

    return {
        "metadata": {
            "description": "S&P 500 Pairs (Fallback)",
            "min_correlation": 0.90 if elite else 0.80,
            "trading_days": 252,
            "total_pairs": 0,
        },
        "pairs": [],
    }


@app.get("/pairs/config")
@app.get("/api/pairs/config")
async def get_pairs_config_endpoint() -> dict[str, Any]:
    """Retrieve the current active pair trading strategy configuration."""
    from engine.detect_setups import load_strategy_config
    return load_strategy_config()


@app.post("/pairs/config")
@app.post("/api/pairs/config")
async def update_pairs_config_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    """Update pair trading strategy parameters in pair_strategy_config.json."""
    global _CACHED_SETUPS_DATA, _SETUPS_MTIME
    from engine.detect_setups import load_strategy_config, save_strategy_config
    current = load_strategy_config()

    def merge_dict(target: dict, source: dict):
        for k, v in source.items():
            if isinstance(v, dict) and k in target and isinstance(target[k], dict):
                merge_dict(target[k], v)
            else:
                target[k] = v

    merge_dict(current, payload)
    success = save_strategy_config(current)
    if not success:
        raise HTTPException(500, "Failed to save strategy config")

    # Invalidate in-memory setups cache so next query re-evaluates with updated config
    _CACHED_SETUPS_DATA = None
    _SETUPS_MTIME = 0.0

    return {"status": "ok", "message": "Strategy configuration updated successfully", "config": current}


@app.get("/pairs/active-setups")
@app.get("/api/pairs/active-setups")
async def get_active_setups(
    threshold: float = 2.0,
    sector: Optional[str] = None,
    search: Optional[str] = None,
    perfect_only: bool = False,
    low_spread_only: bool = False,
    medium_to_low_spread_only: bool = False,
    tradeable_now_only: bool = False,
    max_spread_vol: Optional[float] = None,
    limit: Optional[int] = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Return active divergence trading setups where |Z-score| >= threshold with multi-parameter verification."""
    global _CACHED_SETUPS_DATA, _SETUPS_MTIME

    payload = _load_setups_payload()
    cached_setups = payload.get("active_setups", [])

    # If refresh explicitly requested or cache is completely empty, dynamically recompute
    if refresh or not cached_setups:
        try:
            from engine.detect_setups import detect_active_setups
            new_payload = await asyncio.to_thread(detect_active_setups, z_threshold=threshold)
            _CACHED_SETUPS_DATA = new_payload
            _SETUPS_MTIME = datetime.now().timestamp()
            payload = new_payload
        except Exception as e:
            logger = get_logger("api.main")
            logger.error(f"Failed to refresh active setups dynamically: {e}")

    # Start with all_pairs if available to allow dynamic thresholding, or active_setups
    pairs_pool = payload.get("all_pairs", []) or payload.get("active_setups", [])

    # Filter by absolute Z-score >= threshold
    filtered = [p for p in pairs_pool if abs(p.get("current_z_score", 0.0)) >= threshold]

    if sector and sector.lower() != "all":
        filtered = [p for p in filtered if p.get("sector", "").lower() == sector.lower()]

    if search:
        query = search.strip().upper()
        filtered = [
            p for p in filtered
            if query in p.get("ticker_a", "").upper()
            or query in p.get("ticker_b", "").upper()
            or query in p.get("sector", "").upper()
        ]

    # Format into strict JSON schema payload with multi-parameter metrics & spread tightness
    response_items = []
    for item in filtered:
        z = item.get("current_z_score", 0.0)
        direction = item.get("trade_direction")
        if not direction or direction == "Neutral (No Setup)":
            if z >= threshold:
                direction = f"Short {item['ticker_a']} / Long {item['ticker_b']}"
            elif z <= -threshold:
                direction = f"Long {item['ticker_a']} / Short {item['ticker_b']}"
            else:
                direction = "Neutral"

        pa = max(0.01, float(item.get("last_price_a") or 1.0))
        std_spread = float(item.get("spread_std") or 0.0)
        rel_spread_vol = float(item.get("relative_spread_vol_pct") or round((std_spread / pa) * 100.0, 2))

        is_low_sp = item.get("is_low_spread", rel_spread_vol <= 5.0 and abs(z) <= 3.8)

        cur_s = float(item.get("current_spread") or 0.0)
        mean_s = float(item.get("spread_mean") or 0.0)
        disloc = float(item.get("spread_dislocation") or round(abs(cur_s - mean_s), 4))
        exp_ret = float(item.get("expected_reversion_return_pct") or round((disloc / pa) * 100.0, 2))
        r_dist = max(0.15, 3.5 - min(3.4, abs(z)))
        rr = float(item.get("risk_reward_ratio") or round(abs(z) / r_dist, 2))
        tgt_s = float(item.get("target_exit_spread") or round(mean_s, 4))
        s_dir = 1.0 if z >= 0 else -1.0
        stp_s = float(item.get("stop_loss_spread") or round(cur_s + s_dir * r_dist * std_spread, 4))
        exp_h_days = float(item.get("expected_holding_days") or round(float(item.get("half_life") or 8.5), 1))

        beta_val = max(1e-4, float(item.get("hedge_ratio") or 1.0))
        pb_val = max(0.01, float(item.get("last_price_b") or 1.0))
        pair_cost = float(item.get("pair_unit_cost") or round(pa + (beta_val * pb_val), 2))

        disloc_signed = cur_s - mean_s
        is_short_sp = (z >= 0)
        action_a = item.get("action_a", "SELL SHORT" if is_short_sp else "BUY LONG")
        action_b = item.get("action_b", "BUY LONG" if is_short_sp else "SELL SHORT")
        exit_action_a = item.get("exit_action_a", "BUY TO COVER" if is_short_sp else "SELL TO CLOSE")
        exit_action_b = item.get("exit_action_b", "SELL TO CLOSE" if is_short_sp else "BUY TO COVER")

        tgt_p_a = float(item.get("target_price_a") or round(max(0.01, pa - 0.5 * disloc_signed), 2))
        tgt_p_b = float(item.get("target_price_b") or round(max(0.01, pb_val + 0.5 * (disloc_signed / beta_val)), 2))
        stp_p_a = float(item.get("stop_loss_price_a") or round(max(0.01, pa + 0.5 * (s_dir * r_dist * std_spread)), 2))
        stp_p_b = float(item.get("stop_loss_price_b") or round(max(0.01, pb_val - 0.5 * ((s_dir * r_dist * std_spread) / beta_val)), 2))

        p_dol_a = float(item.get("expected_profit_dollar_a") or round(abs(tgt_p_a - pa), 2))
        p_dol_b = float(item.get("expected_profit_dollar_b") or round(abs(tgt_p_b - pb_val), 2))
        p_pct_a = float(item.get("expected_profit_pct_a") or round((p_dol_a / pa) * 100.0, 2))
        p_pct_b = float(item.get("expected_profit_pct_b") or round((p_dol_b / pb_val) * 100.0, 2))

        is_trade_now = bool(
            item.get("is_tradeable_now", (abs(z) >= threshold and is_low_sp and exp_ret >= 1.5))
        )
        t_ready = item.get("trade_readiness", "READY TO TRADE NOW" if is_trade_now else "ACTIVE SETUP")

        entry = {
            "ticker_a": item["ticker_a"],
            "ticker_b": item["ticker_b"],
            "sector": item.get("sector", "Unknown"),
            "current_z_score": round(float(z), 4),
            "hedge_ratio": round(float(item.get("hedge_ratio", 0.0)), 4),
            "trade_direction": direction,
            "action_a": action_a,
            "action_b": action_b,
            "exit_action_a": exit_action_a,
            "exit_action_b": exit_action_b,
            "target_price_a": tgt_p_a,
            "target_price_b": tgt_p_b,
            "stop_loss_price_a": stp_p_a,
            "stop_loss_price_b": stp_p_b,
            "expected_profit_dollar_a": p_dol_a,
            "expected_profit_dollar_b": p_dol_b,
            "expected_profit_pct_a": p_pct_a,
            "expected_profit_pct_b": p_pct_b,
            "pair_unit_cost": pair_cost,
            "current_spread": round(float(item.get("current_spread", 0.0)), 4),
            "spread_mean": round(float(item.get("spread_mean", 0.0)), 4),
            "spread_std": round(float(item.get("spread_std", 0.0)), 4),
            "relative_spread_vol_pct": round(rel_spread_vol, 2),
            "spread_tier": item.get("spread_tier", "Ultra Tight" if rel_spread_vol <= 2.5 else ("Tight" if rel_spread_vol <= 4.0 else ("Moderate" if rel_spread_vol <= 7.0 else "Wide Spread"))),
            "spread_tightness_score": float(item.get("spread_tightness_score", 90.0)),
            "is_low_spread": is_low_sp,
            "spread_dislocation": disloc,
            "expected_reversion_return_pct": exp_ret,
            "target_exit_spread": tgt_s,
            "stop_loss_spread": stp_s,
            "risk_reward_ratio": rr,
            "expected_holding_days": exp_h_days,
            "is_tradeable_now": is_trade_now,
            "trade_readiness": t_ready,
            "is_medium_to_low_spread": item.get("is_medium_to_low_spread", rel_spread_vol <= 7.0),
            "return_5y_a": item.get("return_5y_a"),
            "return_5y_b": item.get("return_5y_b"),
            "return_1y_a": item.get("return_1y_a"),
            "return_1y_b": item.get("return_1y_b"),
            "return_90d_a": item.get("return_90d_a"),
            "return_90d_b": item.get("return_90d_b"),
            "change_daily_a": item.get("change_daily_a"),
            "change_daily_b": item.get("change_daily_b"),
            "trend_a": item.get("trend_a"),
            "trend_b": item.get("trend_b"),
            "trend_co_movement_score": item.get("trend_co_movement_score"),
            "co_movement_score": float(item.get("co_movement_score", 90.0)),
            "overlap_score": float(item.get("overlap_score", 85.0)),
            "overlap_pct": float(item.get("overlap_pct", 70.0)),
            "overlap_tier": item.get("overlap_tier", "High Overlap"),
            "divergence_score": float(item.get("divergence_score", 95.0)),
            "composite_score": float(item.get("composite_score", 90.0)),
            "last_price_a": round(float(item.get("last_price_a", 0.0)), 2),
            "last_price_b": round(float(item.get("last_price_b", 0.0)), 2),
            "is_active": True,
            "window_bars": item.get("window_bars", 90),
            "historical_correlation": item.get("historical_correlation"),
            "cointegration_pvalue": item.get("cointegration_pvalue"),
            "half_life": item.get("half_life"),
            "hurst_exponent": item.get("hurst_exponent"),
            "adf_t_stat": item.get("adf_t_stat"),
            "zero_crossings": item.get("zero_crossings"),
            "r_squared": item.get("r_squared"),
            "checks": item.get("checks", {}),
            "passed_checks_count": item.get("passed_checks_count", 10),
            "total_checks": item.get("total_checks", 10),
            "quality_score": item.get("quality_score", 100.0),
            "is_perfect_setup": item.get("is_perfect_setup", True),
            "setup_grade": item.get("setup_grade", "PERFECT SETUP"),
        }

        if perfect_only and not entry["is_perfect_setup"]:
            continue

        if low_spread_only and not entry["is_low_spread"]:
            continue

        if medium_to_low_spread_only and not entry["is_medium_to_low_spread"]:
            continue

        if tradeable_now_only and not entry["is_tradeable_now"]:
            continue

        if max_spread_vol is not None and entry["relative_spread_vol_pct"] > max_spread_vol:
            continue

        response_items.append(entry)

    # Sort primarily by composite score, then overlap score, tighter spread, active divergence
    response_items.sort(
        key=lambda x: (
            x.get("composite_score", 0.0),
            x.get("overlap_score", 0.0),
            -x.get("relative_spread_vol_pct", 99.0),
            abs(x.get("current_z_score", 0.0)),
        ),
        reverse=True,
    )
    if limit is not None and limit > 0:
        response_items = response_items[:limit]

    return {
        "metadata": {
            **payload.get("metadata", {}),
            "threshold": threshold,
            "active_setups_count": len(response_items),
            "perfect_only": perfect_only,
            "low_spread_only": low_spread_only,
            "medium_to_low_spread_only": medium_to_low_spread_only,
            "tradeable_now_only": tradeable_now_only,
            "max_spread_vol": max_spread_vol,
        },
        "active_setups": response_items,
        "setups": response_items,
        "pairs": response_items,  # Convenient alias for UI table compatibility
    }


_PAIR_HISTORY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_PAIR_HISTORY_TTL: float = 3600.0 * 4.0  # 4-hour shelf life


@app.get("/pairs/{ticker_a}/{ticker_b}/history")
@app.get("/api/pairs/{ticker_a}/{ticker_b}/history")
async def get_pair_history(
    ticker_a: str,
    ticker_b: str,
    period: str = "5y",
    as_of_date: Optional[str] = Query(None, description="Optional Point-in-Time date YYYY-MM-DD to strictly truncate data up to"),
    refresh: bool = False,
) -> dict[str, Any]:
    """Return 5-year daily price history, rolling spread, and Z-score for TradingView-style charts."""
    global _PAIR_HISTORY_CACHE
    cache_key = f"{ticker_a.upper()}-{ticker_b.upper()}-{period}-{as_of_date or 'live'}"
    now_ts = datetime.now(timezone.utc).timestamp()

    if not refresh and cache_key in _PAIR_HISTORY_CACHE:
        cached_ts, cached_data = _PAIR_HISTORY_CACHE[cache_key]
        if now_ts - cached_ts < _PAIR_HISTORY_TTL:
            return cached_data

    try:
        from engine.detect_setups import get_pair_history_series
        result = await asyncio.to_thread(
            get_pair_history_series,
            ticker_a=ticker_a,
            ticker_b=ticker_b,
            period=period,
            as_of_date=as_of_date,
        )
        _PAIR_HISTORY_CACHE[cache_key] = (now_ts, result)
        return result
    except Exception as e:
        logger = get_logger("api.main")
        logger.error(f"Failed to fetch history for {ticker_a}/{ticker_b}: {e}")
        raise HTTPException(
            status_code=404,
            detail=f"Failed to load historical series for {ticker_a}/{ticker_b}: {str(e)}",
        )


@app.post("/pairs/preload-top")
@app.get("/pairs/preload-top")
@app.post("/api/pairs/preload-top")
@app.get("/api/pairs/preload-top")
async def preload_top_setups(
    limit: int = 10,
    payload: Optional[dict[str, Any]] = Body(None),
) -> dict[str, Any]:
    """Pre-download and warm cache for top pairs 5-year historical stock data."""
    global _PAIR_HISTORY_CACHE
    from engine.detect_setups import get_pair_history_series

    pairs_to_load = []
    if payload and "pairs" in payload and isinstance(payload["pairs"], list):
        pairs_to_load = payload["pairs"][:limit]
    else:
        active_resp = await get_active_setups(threshold=2.0, limit=limit)
        pairs_to_load = active_resp.get("setups", [])

    if not pairs_to_load:
        elite_resp = await get_elite_pairs()
        pairs_to_load = elite_resp.get("pairs", [])[:limit]

    preloaded: list[str] = []
    errors: list[str] = []
    now_ts = datetime.now(timezone.utc).timestamp()

    async def _fetch_one(p: dict[str, Any]):
        t_a = p.get("ticker_a", "").strip().upper()
        t_b = p.get("ticker_b", "").strip().upper()
        if not t_a or not t_b:
            return
        cache_key = f"{t_a}-{t_b}-5y"
        if cache_key in _PAIR_HISTORY_CACHE:
            cached_ts, _ = _PAIR_HISTORY_CACHE[cache_key]
            if now_ts - cached_ts < _PAIR_HISTORY_TTL:
                preloaded.append(f"{t_a}/{t_b}")
                return
        try:
            hist = await asyncio.to_thread(get_pair_history_series, ticker_a=t_a, ticker_b=t_b, period="5y")
            _PAIR_HISTORY_CACHE[cache_key] = (now_ts, hist)
            preloaded.append(f"{t_a}/{t_b}")
        except Exception as ex:
            errors.append(f"{t_a}/{t_b}: {str(ex)}")

    tasks = [_fetch_one(p) for p in pairs_to_load]
    if tasks:
        await asyncio.gather(*tasks)

    return {
        "status": "success",
        "requested_count": len(pairs_to_load),
        "preloaded_count": len(preloaded),
        "preloaded_pairs": preloaded,
        "errors": errors,
    }


@app.get("/pairs/elite")
@app.get("/api/pairs/elite")
async def get_elite_pairs(
    sector: Optional[str] = None,
    min_corr: Optional[float] = None,
    search: Optional[str] = None,
) -> dict[str, Any]:
    """Return 7-stage gauntlet elite curated pairs."""
    return await get_pairs(sector=sector, min_corr=min_corr, search=search, elite=True)


@app.get("/pairs")
@app.get("/api/pairs")
async def get_pairs(
    sector: Optional[str] = None,
    min_corr: Optional[float] = None,
    search: Optional[str] = None,
    elite: bool = False,
) -> dict[str, Any]:
    """Return S&P 500 sector-isolated correlated pairs and cluster networks."""
    payload = _load_pairs_payload(elite=elite)
    pairs = payload.get("pairs", [])

    if sector and sector.lower() != "all":
        pairs = [p for p in pairs if p["sector"].lower() == sector.lower()]

    if min_corr is not None:
        pairs = [p for p in pairs if p["correlation"] >= min_corr]

    if search:
        query = search.strip().upper()
        pairs = [
            p for p in pairs
            if query in p["ticker_a"].upper() or query in p["ticker_b"].upper() or query in p["sector"].upper()
        ]

    return {
        "metadata": {
            **payload.get("metadata", {}),
            "filtered_count": len(pairs),
            "total_count": len(payload.get("pairs", [])),
        },
        "clusters": payload.get("clusters", {}),
        "pairs": pairs,
    }



# --------------------------------------------------------------------------- #
# Static SPA serving — the React frontend (frontend/dist). Mounted LAST so all
# API routes take precedence; any unmatched path returns index.html for
# client-side routing.
# --------------------------------------------------------------------------- #
from pathlib import Path as _Path  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

_FRONTEND_DIST = _Path(__file__).resolve().parent.parent / "frontend" / "dist"
if (_FRONTEND_DIST / "index.html").exists():
    app.mount(
        "/assets",
        StaticFiles(directory=str(_FRONTEND_DIST / "assets")),
        name="assets",
    )

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str):  # noqa: ANN001
        """Serve index.html for any non-API, non-asset route (SPA routing)."""
        candidate = _FRONTEND_DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_FRONTEND_DIST / "index.html")

    log.info("Serving React SPA from %s", _FRONTEND_DIST)
else:
    log.warning("frontend/dist not found — run `npm run build` in frontend/")


def _auto_run_name(config: BacktestConfig) -> str:
    sig = config.params.signature()
    days = (config.end_date - config.start_date).days
    years = max(1, round(days / 365))
    return f"{datetime.now().strftime('%Y-%m-%d_%H%M')}_{sig}_{years}y_{config.timeframe}"


def serve() -> None:
    """Run the API with uvicorn."""
    import uvicorn
    uvicorn.run("api.main:app", host=API_HOST, port=API_PORT, log_level="info", reload=False)


if __name__ == "__main__":
    serve()
