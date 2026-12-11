"""Signal Desk persistence (SQLite, same DB as the rest of the platform).

All tables are prefixed `desk_` and created on demand — nothing here touches
any existing table.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from ...db.schema import get_connection

_ready = False


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_tables() -> None:
    global _ready
    if _ready:
        return
    conn = get_connection()
    try:
        # One article can concern two watched stocks, so the key is (url, symbol).
        # An early build keyed on url alone; that table only ever held a seen-
        # headline cache, so it is simply rebuilt.
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                           "AND name='desk_news'").fetchone()
        if row and "UNIQUE (url, symbol)" not in (row[0] or ""):
            conn.execute("DROP TABLE desk_news")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS desk_universe (
                as_of TEXT NOT NULL, symbol TEXT NOT NULL, rank INTEGER,
                score REAL, price REAL, atr REAL, atr_pct REAL,
                intraday_share REAL, rel_volume REAL, dollar_vol REAL,
                news_count INTEGER, earnings_date TEXT, earnings_reported INTEGER,
                reason TEXT,
                PRIMARY KEY (as_of, symbol)
            );
            CREATE TABLE IF NOT EXISTS desk_news (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL, symbol TEXT NOT NULL,
                published_et TEXT, source TEXT, title TEXT, snippet TEXT,
                kind TEXT, seen_at TEXT, triage TEXT DEFAULT 'pending',
                triage_note TEXT,
                UNIQUE (url, symbol)
            );
            CREATE INDEX IF NOT EXISTS ix_desk_news_symbol ON desk_news(symbol, published_et);
            CREATE TABLE IF NOT EXISTS desk_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT, symbol TEXT, side INTEGER, conviction INTEGER,
                event_type TEXT, thesis TEXT, expected_move_pct REAL,
                horizon_days INTEGER, key_risk TEXT, invalidation TEXT,
                news_ids TEXT, ref_price REAL, atr REAL,
                status TEXT, reject_reason TEXT, expires_at TEXT,
                trade_id INTEGER, plan TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_desk_signals_status ON desk_signals(status);
            CREATE TABLE IF NOT EXISTS desk_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id INTEGER, symbol TEXT, side INTEGER, qty INTEGER,
                entry_price REAL, entry_at TEXT, entry_session TEXT,
                entry_day TEXT, deadline TEXT,
                stop_price REAL, init_stop_dist REAL, target_price REAL,
                breakeven_done INTEGER DEFAULT 0,
                status TEXT DEFAULT 'open',
                exit_price REAL, exit_at TEXT, exit_reason TEXT, exit_session TEXT,
                pnl_usd REAL, r_multiple REAL,
                last_price REAL, last_marked_at TEXT, mfe_r REAL DEFAULT 0,
                mae_r REAL DEFAULT 0, thesis TEXT,
                exit_requested TEXT, earnings_ack TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_desk_trades_status ON desk_trades(status);
            CREATE TABLE IF NOT EXISTS desk_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, kind TEXT, symbol TEXT, message TEXT, data TEXT
            );
            CREATE TABLE IF NOT EXISTS desk_state (
                key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()
    _ready = True


def _rows(sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    ensure_tables()
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _exec(sql: str, args: tuple = ()) -> int:
    ensure_tables()
    conn = get_connection()
    try:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.lastrowid or 0
    finally:
        conn.close()


# ---- heartbeat / activity feed ------------------------------------------- #

def set_state(key: str, value: Any) -> None:
    _exec(
        "INSERT INTO desk_state (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json.dumps(value, default=str), utcnow()),
    )


def get_state(key: str, default: Any = None) -> Any:
    rows = _rows("SELECT value FROM desk_state WHERE key=?", (key,))
    if not rows:
        return default
    try:
        return json.loads(rows[0]["value"])
    except (TypeError, ValueError):
        return default


def all_state() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for r in _rows("SELECT key, value, updated_at FROM desk_state"):
        try:
            out[r["key"]] = {"value": json.loads(r["value"]), "updated_at": r["updated_at"]}
        except (TypeError, ValueError):
            pass
    return out


def log_event(kind: str, message: str, symbol: Optional[str] = None,
              data: Optional[dict] = None) -> None:
    _exec(
        "INSERT INTO desk_events (ts, kind, symbol, message, data) VALUES (?, ?, ?, ?, ?)",
        (utcnow(), kind, symbol, message[:600],
         json.dumps(data, default=str) if data else None),
    )


def recent_events(limit: int = 100) -> list[dict[str, Any]]:
    return _rows("SELECT * FROM desk_events ORDER BY id DESC LIMIT ?", (limit,))


def prune_events(keep: int = 5000) -> None:
    _exec("DELETE FROM desk_events WHERE id <= "
          "(SELECT COALESCE(MAX(id), 0) - ? FROM desk_events)", (keep,))


# ---- universe ------------------------------------------------------------- #

def save_universe(as_of: str, rows: list[dict[str, Any]]) -> None:
    ensure_tables()
    conn = get_connection()
    try:
        conn.execute("DELETE FROM desk_universe WHERE as_of=?", (as_of,))
        conn.executemany(
            """INSERT INTO desk_universe
               (as_of, symbol, rank, score, price, atr, atr_pct, intraday_share,
                rel_volume, dollar_vol, news_count, earnings_date,
                earnings_reported, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(as_of, r["symbol"], r.get("rank"), r.get("score"), r.get("price"),
              r.get("atr"), r.get("atr_pct"), r.get("intraday_share"),
              r.get("rel_volume"), r.get("dollar_vol"), r.get("news_count"),
              r.get("earnings_date"), 1 if r.get("earnings_reported") else 0,
              r.get("reason")) for r in rows],
        )
        # keep ~60 snapshots of history
        conn.execute(
            "DELETE FROM desk_universe WHERE as_of NOT IN "
            "(SELECT DISTINCT as_of FROM desk_universe ORDER BY as_of DESC LIMIT 60)")
        conn.commit()
    finally:
        conn.close()


def current_universe() -> list[dict[str, Any]]:
    return _rows(
        "SELECT * FROM desk_universe WHERE as_of = "
        "(SELECT MAX(as_of) FROM desk_universe) ORDER BY rank")


# ---- news ----------------------------------------------------------------- #

def add_news(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Insert unseen items; return only the ones that were new (with ids)."""
    ensure_tables()
    fresh: list[dict[str, Any]] = []
    conn = get_connection()
    try:
        for it in items:
            cur = conn.execute(
                """INSERT OR IGNORE INTO desk_news
                   (url, symbol, published_et, source, title, snippet, kind, seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (it["url"], it["symbol"], it.get("published_et"), it.get("source"),
                 it.get("title"), it.get("snippet"), it.get("kind"), utcnow()),
            )
            if cur.rowcount:
                fresh.append({**it, "id": cur.lastrowid})
        conn.commit()
    finally:
        conn.close()
    return fresh


def mark_news(ids: list[int], triage: str, note: str = "") -> None:
    if not ids:
        return
    ensure_tables()
    conn = get_connection()
    try:
        conn.executemany(
            "UPDATE desk_news SET triage=?, triage_note=? WHERE id=?",
            [(triage, note[:300], i) for i in ids])
        conn.commit()
    finally:
        conn.close()


def news_for_symbol(symbol: str, limit: int = 15) -> list[dict[str, Any]]:
    return _rows(
        "SELECT * FROM desk_news WHERE symbol=? ORDER BY published_et DESC, id DESC LIMIT ?",
        (symbol, limit))


def pending_news(symbols: list[str]) -> list[dict[str, Any]]:
    """Items not yet judged (new this cycle, or left over from a cycle where
    the model was unreachable)."""
    if not symbols:
        return []
    marks = ",".join("?" for _ in symbols)
    return _rows(
        f"SELECT * FROM desk_news WHERE triage='pending' AND symbol IN ({marks}) "
        "ORDER BY published_et DESC, id DESC", tuple(symbols))


def recent_news(limit: int = 80) -> list[dict[str, Any]]:
    return _rows("SELECT * FROM desk_news ORDER BY id DESC LIMIT ?", (limit,))


def news_count() -> int:
    return _rows("SELECT COUNT(*) AS n FROM desk_news")[0]["n"]


def prune_news(keep_days: int = 30) -> None:
    _exec("DELETE FROM desk_news WHERE seen_at < datetime('now', ?)",
          (f"-{int(keep_days)} days",))


# ---- signals -------------------------------------------------------------- #

def add_signal(sig: dict[str, Any]) -> int:
    return _exec(
        """INSERT INTO desk_signals
           (created_at, symbol, side, conviction, event_type, thesis,
            expected_move_pct, horizon_days, key_risk, invalidation, news_ids,
            ref_price, atr, status, reject_reason, expires_at, plan)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (utcnow(), sig["symbol"], sig.get("side"), sig.get("conviction"),
         sig.get("event_type"), sig.get("thesis"), sig.get("expected_move_pct"),
         sig.get("horizon_days"), sig.get("key_risk"), sig.get("invalidation"),
         json.dumps(sig.get("news_ids") or []), sig.get("ref_price"),
         sig.get("atr"), sig.get("status"), sig.get("reject_reason"),
         sig.get("expires_at"), json.dumps(sig.get("plan") or {})),
    )


def update_signal(signal_id: int, **fields: Any) -> None:
    if not fields:
        return
    if "plan" in fields and not isinstance(fields["plan"], str):
        fields["plan"] = json.dumps(fields["plan"])
    cols = ", ".join(f"{k}=?" for k in fields)
    _exec(f"UPDATE desk_signals SET {cols} WHERE id=?", (*fields.values(), signal_id))


def supersede_pending(symbol: str, reason: str) -> int:
    """Cancel any signal still waiting to fill on `symbol` (newer news has
    overtaken it). Returns how many were cancelled."""
    ensure_tables()
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE desk_signals SET status='superseded', reject_reason=? "
            "WHERE symbol=? AND status='pending'", (reason[:300], symbol))
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def signals_since(symbol: str, since_utc: str) -> list[dict[str, Any]]:
    """This symbol's decisions since `since_utc`, oldest first."""
    return _rows("SELECT * FROM desk_signals WHERE symbol=? AND created_at>=? "
                 "ORDER BY id", (symbol, since_utc))


def signals(status: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
    if status:
        return _rows("SELECT * FROM desk_signals WHERE status=? ORDER BY id DESC LIMIT ?",
                     (status, limit))
    return _rows("SELECT * FROM desk_signals ORDER BY id DESC LIMIT ?", (limit,))


# ---- trades --------------------------------------------------------------- #

def add_trade(t: dict[str, Any]) -> int:
    return _exec(
        """INSERT INTO desk_trades
           (signal_id, symbol, side, qty, entry_price, entry_at, entry_session,
            entry_day, deadline, stop_price, init_stop_dist, target_price,
            status, last_price, last_marked_at, thesis, earnings_ack)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
        (t.get("signal_id"), t["symbol"], t["side"], t["qty"], t["entry_price"],
         utcnow(), t.get("entry_session"), t["entry_day"], t["deadline"],
         t["stop_price"], t["init_stop_dist"], t["target_price"],
         t["entry_price"], utcnow(), t.get("thesis"), t.get("earnings_ack")),
    )


def update_trade(trade_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    _exec(f"UPDATE desk_trades SET {cols} WHERE id=?", (*fields.values(), trade_id))


def close_trade(trade_id: int, **fields: Any) -> bool:
    """Mark an OPEN trade closed. Returns False if it was already closed, so
    two racing exits (a stop and a manual close, say) can never both book."""
    ensure_tables()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = get_connection()
    try:
        cur = conn.execute(
            f"UPDATE desk_trades SET status='closed', {cols} "
            "WHERE id=? AND status='open'", (*fields.values(), trade_id))
        conn.commit()
        return bool(cur.rowcount)
    finally:
        conn.close()


def open_trades() -> list[dict[str, Any]]:
    return _rows("SELECT * FROM desk_trades WHERE status='open' ORDER BY id")


def closed_trades(limit: int = 500) -> list[dict[str, Any]]:
    return _rows(
        "SELECT * FROM desk_trades WHERE status='closed' ORDER BY exit_at DESC, id DESC LIMIT ?",
        (limit,))


def all_closed_chronological() -> list[dict[str, Any]]:
    return _rows("SELECT * FROM desk_trades WHERE status='closed' ORDER BY exit_at, id")


def get_trade(trade_id: int) -> Optional[dict[str, Any]]:
    rows = _rows("SELECT * FROM desk_trades WHERE id=?", (trade_id,))
    return rows[0] if rows else None


def trades_opened_on(entry_day: str) -> int:
    return _rows("SELECT COUNT(*) AS n FROM desk_trades WHERE entry_day=?",
                 (entry_day,))[0]["n"]


def realized_pnl() -> float:
    return float(_rows("SELECT COALESCE(SUM(pnl_usd), 0) AS s FROM desk_trades "
                       "WHERE status='closed'")[0]["s"] or 0.0)
