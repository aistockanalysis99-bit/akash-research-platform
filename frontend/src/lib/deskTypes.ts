// Signal Desk — shapes returned by /desk/overview.

export interface DeskBucket {
  trades: number;
  wins?: number;
  losses?: number;
  win_rate_pct?: number;
  total_pnl?: number;
  avg_win?: number;
  avg_loss?: number;
  expectancy_r?: number;
  profit_factor?: number | null;
  best_r?: number;
  worst_r?: number;
}

export interface DeskStats {
  start_capital: number;
  equity: number;
  realized_pnl: number;
  unrealized_pnl: number;
  return_pct: number;
  max_drawdown_pct: number;
  overall: DeskBucket;
  long: DeskBucket;
  short: DeskBucket;
  by_exit_reason: Record<string, DeskBucket>;
  avg_hold_days: number | null;
  same_day_exits: number;
  open_trades: number;
  first_trade_at: string | null;
  equity_curve: { t: string | null; equity: number; trade: string | null }[];
  go_live_gate: {
    ready: boolean;
    checks: { name: string; value: number | null; pass: boolean }[];
  };
}

export interface DeskTrade {
  id: number;
  symbol: string;
  side: number;
  qty: number;
  entry_price: number;
  entry_at: string;
  entry_session: string | null;
  entry_day: string;
  deadline: string;
  stop_price: number;
  init_stop_dist: number;
  target_price: number;
  breakeven_done: number;
  status: string;
  exit_price: number | null;
  exit_at: string | null;
  exit_reason: string | null;
  pnl_usd: number | null;
  r_multiple: number | null;
  last_price: number | null;
  last_marked_at: string | null;
  thesis: string | null;
  exit_requested: string | null;
  unrealized_usd?: number;
  unrealized_r?: number;
}

export interface DeskSignal {
  id: number;
  created_at: string;
  symbol: string;
  side: number;
  conviction: number;
  event_type: string | null;
  thesis: string | null;
  expected_move_pct: number | null;
  horizon_days: number | null;
  key_risk: string | null;
  invalidation: string | null;
  status: string;
  reject_reason: string | null;
  trade_id: number | null;
}

export interface DeskUniverseRow {
  as_of: string;
  symbol: string;
  rank: number;
  score: number;
  price: number | null;
  atr_pct: number | null;
  intraday_share: number | null;
  rel_volume: number | null;
  dollar_vol: number | null;
  news_count: number | null;
  earnings_date: string | null;
  reason: string | null;
}

export interface DeskEvent {
  id: number;
  ts: string;
  kind: string;
  symbol: string | null;
  message: string;
}

export interface DeskSetting {
  value: boolean | number | string;
  default: boolean | number | string;
  kind: "bool" | "int" | "float" | "str";
  min: number | null;
  max: number | null;
  label: string;
}

export interface DeskStatus {
  enabled: boolean;
  paper_only: boolean;
  now_et: string;
  session: string;
  brain: {
    ok: boolean;
    configured: boolean;
    model?: string;
    latency_s?: number;
    error?: string | null;
  };
  last_brain_call: { ok?: boolean; at?: string; triage_secs?: number; items?: number; error?: string } | null;
  news_cycle: {
    at?: string; fetched?: number; new?: number; to_triage?: number;
    flagged?: string[]; secs?: number; error?: string; skipped?: string;
  } | null;
  mark_cycle: { at?: string; open?: number; pending?: number; error?: string } | null;
  universe: { as_of?: string; count?: number; ranked_from?: number } | null;
  telegram?: {
    on: boolean; use_topic: boolean;
    topic: { name?: string; group?: string; created_at?: string } | null;
    error?: string | null;
  };
  running: { news: boolean; mark: boolean };
  open_trades: number;
  pending_signals: number;
  equity: number;
}

export interface DeskOverview {
  status: DeskStatus;
  stats: DeskStats;
  open_trades: DeskTrade[];
  closed_trades: DeskTrade[];
  signals: DeskSignal[];
  universe: DeskUniverseRow[];
  events: DeskEvent[];
  settings: Record<string, DeskSetting>;
}
