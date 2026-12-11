import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, CheckCircle2, Cpu, Radar, RefreshCw, Send, XCircle } from "lucide-react";
import { api } from "@/lib/api";
import type {
  DeskEvent, DeskOverview, DeskSetting, DeskSignal, DeskStats, DeskTrade,
} from "@/lib/deskTypes";
import {
  Badge, Button, Card, EmptyState, ErrorBox, Loading, PageTitle, Spinner, StatCard,
} from "@/components/ui";
import { cn } from "@/lib/utils";

// ---- formatting helpers ---------------------------------------------------
const usd = (v?: number | null, digits = 0) =>
  v == null ? "—" : `${v < 0 ? "-" : ""}$${Math.abs(v).toLocaleString(undefined, {
    minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
const px = (v?: number | null) => (v == null ? "—" : v.toFixed(2));
const rFmt = (v?: number | null) => (v == null ? "—" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}R`);
const pnlCls = (v?: number | null) =>
  v == null || v === 0 ? "text-gray-400" : v > 0 ? "text-pos" : "text-neg";

function ago(iso?: string | null): string {
  if (!iso) return "never";
  const t = Date.parse(iso.endsWith("Z") ? iso : `${iso}Z`);
  if (Number.isNaN(t)) return "—";
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 90) return `${s}s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 172800) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

function when(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso.endsWith("Z") ? iso : `${iso}Z`);
  return d.toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const SESSION_LABEL: Record<string, string> = {
  regular: "Regular session", pre: "Pre-market", post: "After hours",
  overnight: "Overnight session", weekend: "Weekend — market closed",
};

const REASON_LABEL: Record<string, string> = {
  target: "Target hit", stop: "Stop hit", breakeven_stop: "Stopped at entry",
  quick_profit: "Same-day profit taken", day_end_profit: "Profit taken at the close",
  time_limit: "Time limit", pre_earnings: "Closed before earnings",
  news_exit: "News broke the thesis", manual: "Closed by hand",
  stale_forced: "No quote for days — closed at last price",
};

function SideBadge({ side }: { side: number }) {
  return side > 0
    ? <Badge className="border-pos/40 bg-pos/10 text-pos text-[10px]">LONG</Badge>
    : <Badge className="border-neg/40 bg-neg/10 text-neg text-[10px]">SHORT</Badge>;
}

// ---- status strip ---------------------------------------------------------
function StatusStrip({ o }: { o: DeskOverview }) {
  const s = o.status;
  const brainOk = s.brain?.ok;
  const nc = s.news_cycle;
  return (
    <Card className="mb-5 flex flex-wrap items-center gap-x-6 gap-y-2 text-sm">
      <div className="flex items-center gap-2">
        <Cpu className={cn("h-4 w-4", brainOk ? "text-pos" : "text-neg")} />
        <span className="text-gray-400">DGX brain</span>
        <span className={cn("font-semibold", brainOk ? "text-pos" : "text-neg")}>
          {brainOk ? "online" : s.brain?.configured ? "unreachable" : "not connected"}
        </span>
        {!brainOk && s.brain?.error && (
          <span className="text-xs text-gray-500">({s.brain.error})</span>
        )}
      </div>
      <div className="flex items-center gap-2">
        <Radar className={cn("h-4 w-4", s.running.news ? "text-brand animate-pulse" : "text-gray-500")} />
        <span className="text-gray-400">Last news scan</span>
        <span className="text-gray-200">{s.running.news ? "running now" : ago(nc?.at)}</span>
        {nc?.new != null && (
          <span className="text-xs text-gray-500">
            {nc.new} new headline{nc.new === 1 ? "" : "s"}
            {nc.flagged?.length ? `, ${nc.flagged.length} flagged` : ""}
          </span>
        )}
      </div>
      <div className="flex items-center gap-2">
        <Activity className="h-4 w-4 text-gray-500" />
        <span className="text-gray-200">{SESSION_LABEL[s.session] || s.session}</span>
        <span className="text-xs text-gray-500">{s.now_et} ET</span>
      </div>
      {s.telegram?.on && (
        <div className="flex items-center gap-2">
          <Send className={cn("h-4 w-4", s.telegram.use_topic && !s.telegram.topic ? "text-warn" : "text-pos")} />
          <span className="text-gray-400">Telegram</span>
          <span className="text-gray-200">
            {s.telegram.topic
              ? `topic "${s.telegram.topic.name}"`
              : s.telegram.use_topic ? "topic not set up yet" : "main chat"}
          </span>
          {!s.telegram.topic && s.telegram.error && (
            <span className="text-xs text-gray-500">({s.telegram.error})</span>
          )}
        </div>
      )}
      <div className="ml-auto flex items-center gap-2">
        {!s.enabled && <Badge className="border-neg/40 bg-neg/10 text-neg">DESK OFF</Badge>}
        <Badge className="border-warn/40 bg-warn/10 text-warn">PAPER ONLY</Badge>
      </div>
    </Card>
  );
}

// ---- equity curve ---------------------------------------------------------
function EquityCurve({ stats }: { stats: DeskStats }) {
  const pts = stats.equity_curve;
  const [hover, setHover] = useState<number | null>(null);
  const W = 800, H = 180, PAD = 8;
  const geo = useMemo(() => {
    const vals = pts.map((p) => p.equity);
    const lo = Math.min(...vals), hi = Math.max(...vals);
    const span = hi - lo || 1;
    const x = (i: number) => PAD + (pts.length > 1 ? (i / (pts.length - 1)) * (W - 2 * PAD) : 0);
    const y = (v: number) => H - PAD - ((v - lo) / span) * (H - 2 * PAD);
    return { x, y, base: y(stats.start_capital),
             line: pts.map((p, i) => `${x(i)},${y(p.equity)}`).join(" ") };
  }, [pts, stats.start_capital]);

  if (pts.length < 2) {
    return (
      <Card className="mb-5">
        <div className="text-sm font-semibold text-gray-200 mb-1">Paper equity</div>
        <div className="text-sm text-gray-500 py-8 text-center">
          The curve starts with the first closed trade.
        </div>
      </Card>
    );
  }
  const up = stats.equity >= stats.start_capital;
  const h = hover != null ? pts[hover] : null;
  return (
    <Card className="mb-5">
      <div className="flex items-baseline justify-between mb-2">
        <div className="text-sm font-semibold text-gray-200">Paper equity, trade by trade</div>
        <div className="text-xs text-gray-500">
          {h ? `${h.trade ?? "start"} · ${usd(h.equity)}${h.t ? ` · ${when(h.t)}` : ""}`
             : `${usd(stats.start_capital)} start → ${usd(stats.equity)} now`}
        </div>
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-44" preserveAspectRatio="none"
           onMouseLeave={() => setHover(null)}
           onMouseMove={(e) => {
             const r = e.currentTarget.getBoundingClientRect();
             const f = (e.clientX - r.left) / r.width;
             setHover(Math.max(0, Math.min(pts.length - 1, Math.round(f * (pts.length - 1)))));
           }}>
        <line x1={PAD} x2={W - PAD} y1={geo.base} y2={geo.base}
              stroke="currentColor" className="text-line" strokeDasharray="4 4" />
        <polyline points={geo.line} fill="none" strokeWidth={2} vectorEffect="non-scaling-stroke"
                  stroke="currentColor" className={up ? "text-pos" : "text-neg"} />
        {hover != null && (
          <circle cx={geo.x(hover)} cy={geo.y(pts[hover].equity)} r={4}
                  fill="currentColor" className={up ? "text-pos" : "text-neg"} />
        )}
      </svg>
    </Card>
  );
}

// ---- go-live gate ---------------------------------------------------------
function GateCard({ stats }: { stats: DeskStats }) {
  const g = stats.go_live_gate;
  return (
    <Card className="mb-5">
      <div className="flex items-center justify-between mb-3">
        <div className="text-sm font-semibold text-gray-200">Go-live gate</div>
        <Badge className={g.ready ? "border-pos/40 bg-pos/10 text-pos"
                                  : "border-line bg-bg-hover text-gray-400"}>
          {g.ready ? "PASSED — ready to discuss live capital" : "NOT YET"}
        </Badge>
      </div>
      <p className="text-xs text-gray-500 mb-3">
        Set before the first trade so the paper record is judged honestly. All four must hold.
      </p>
      <ul className="space-y-1.5">
        {g.checks.map((c) => (
          <li key={c.name} className="flex items-center gap-2 text-sm">
            {c.pass ? <CheckCircle2 className="h-4 w-4 text-pos shrink-0" />
                    : <XCircle className="h-4 w-4 text-gray-600 shrink-0" />}
            <span className={c.pass ? "text-gray-200" : "text-gray-400"}>{c.name}</span>
            <span className="ml-auto stat-num text-gray-300">{c.value ?? "—"}</span>
          </li>
        ))}
      </ul>
    </Card>
  );
}

// ---- tables ---------------------------------------------------------------
function OpenTrades({ trades, onClose, closing }: {
  trades: DeskTrade[]; onClose: (id: number) => void; closing: boolean;
}) {
  return (
    <Card className="p-0 overflow-hidden mb-5">
      <div className="px-4 py-3 border-b border-line text-sm font-semibold text-gray-200">
        Open paper trades <span className="text-gray-500 font-normal">({trades.length})</span>
      </div>
      {trades.length === 0 ? (
        <div className="text-sm text-gray-500 py-8 text-center">No open trades.</div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm min-w-[860px]">
            <thead>
              <tr className="border-b border-line bg-bg-soft text-xs text-gray-500">
                <th className="text-left p-2.5">Stock</th>
                <th className="text-right p-2.5">Shares</th>
                <th className="text-right p-2.5">Entry</th>
                <th className="text-right p-2.5">Now</th>
                <th className="text-right p-2.5">Stop</th>
                <th className="text-right p-2.5">Target</th>
                <th className="text-right p-2.5">Unrealized</th>
                <th className="text-right p-2.5">Hold until</th>
                <th className="p-2.5" />
              </tr>
            </thead>
            <tbody>
              {trades.map((t) => (
                <tr key={t.id} className="border-b border-line/40" title={t.thesis || ""}>
                  <td className="p-2.5">
                    <span className="font-semibold text-gray-200 mr-2">{t.symbol}</span>
                    <SideBadge side={t.side} />
                    <div className="text-[11px] text-gray-500 mt-0.5">opened {when(t.entry_at)}</div>
                  </td>
                  <td className="p-2.5 text-right stat-num">{t.qty}</td>
                  <td className="p-2.5 text-right stat-num">{px(t.entry_price)}</td>
                  <td className="p-2.5 text-right stat-num">{px(t.last_price)}</td>
                  <td className="p-2.5 text-right stat-num">
                    {px(t.stop_price)}
                    {t.breakeven_done ? <span className="text-[10px] text-gray-500 ml-1">at entry</span> : null}
                  </td>
                  <td className="p-2.5 text-right stat-num">{px(t.target_price)}</td>
                  <td className={cn("p-2.5 text-right stat-num font-semibold", pnlCls(t.unrealized_usd))}>
                    {usd(t.unrealized_usd)} <span className="text-xs font-normal">{rFmt(t.unrealized_r)}</span>
                  </td>
                  <td className="p-2.5 text-right text-gray-400">{t.deadline}</td>
                  <td className="p-2.5 text-right">
                    {t.exit_requested ? (
                      <span className="text-xs text-warn">closing at next quote</span>
                    ) : (
                      <Button variant="danger" className="px-2 py-1 text-xs" disabled={closing}
                              onClick={() => {
                                if (window.confirm(`Close the ${t.symbol} paper trade at the current quote?`)) onClose(t.id);
                              }}>
                        Close
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function ClosedTrades({ trades }: { trades: DeskTrade[] }) {
  return (
    <Card className="p-0 overflow-hidden mb-5">
      <div className="px-4 py-3 border-b border-line text-sm font-semibold text-gray-200">
        Closed trades <span className="text-gray-500 font-normal">({trades.length})</span>
      </div>
      {trades.length === 0 ? (
        <div className="text-sm text-gray-500 py-8 text-center">Nothing closed yet.</div>
      ) : (
        <div className="overflow-x-auto max-h-[420px] overflow-y-auto">
          <table className="w-full text-sm min-w-[760px]">
            <thead className="sticky top-0">
              <tr className="border-b border-line bg-bg-soft text-xs text-gray-500">
                <th className="text-left p-2.5">Stock</th>
                <th className="text-left p-2.5">Opened</th>
                <th className="text-left p-2.5">Closed</th>
                <th className="text-right p-2.5">Entry</th>
                <th className="text-right p-2.5">Exit</th>
                <th className="text-left p-2.5">Why it closed</th>
                <th className="text-right p-2.5">P&L</th>
                <th className="text-right p-2.5">Result</th>
              </tr>
            </thead>
            <tbody>
              {trades.map((t) => (
                <tr key={t.id} className="border-b border-line/40" title={t.thesis || ""}>
                  <td className="p-2.5">
                    <span className="font-semibold text-gray-200 mr-2">{t.symbol}</span>
                    <SideBadge side={t.side} />
                  </td>
                  <td className="p-2.5 text-gray-400">{when(t.entry_at)}</td>
                  <td className="p-2.5 text-gray-400">{when(t.exit_at)}</td>
                  <td className="p-2.5 text-right stat-num">{px(t.entry_price)}</td>
                  <td className="p-2.5 text-right stat-num">{px(t.exit_price)}</td>
                  <td className="p-2.5 text-gray-300">
                    {REASON_LABEL[t.exit_reason || ""] || t.exit_reason || "—"}
                  </td>
                  <td className={cn("p-2.5 text-right stat-num font-semibold", pnlCls(t.pnl_usd))}>
                    {usd(t.pnl_usd)}
                  </td>
                  <td className={cn("p-2.5 text-right stat-num", pnlCls(t.r_multiple))}>
                    {rFmt(t.r_multiple)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

const SIGNAL_STYLE: Record<string, string> = {
  filled: "border-pos/40 bg-pos/10 text-pos",
  pending: "border-warn/40 bg-warn/10 text-warn",
  exit_call: "border-neg/40 bg-neg/10 text-neg",
  passed: "border-line bg-bg-hover text-gray-400",
  rejected: "border-line bg-bg-hover text-gray-400",
  expired: "border-line bg-bg-hover text-gray-500",
  superseded: "border-line bg-bg-hover text-gray-500",
};
const SIGNAL_LABEL: Record<string, string> = {
  filled: "TRADED", pending: "WAITING", exit_call: "EXIT CALL",
  passed: "NO TRADE", rejected: "BLOCKED BY RULES", expired: "EXPIRED",
  superseded: "OVERTAKEN BY NEWER NEWS",
};

function Signals({ signals }: { signals: DeskSignal[] }) {
  return (
    <Card className="mb-5">
      <div className="text-sm font-semibold text-gray-200 mb-1">Decisions on flagged news</div>
      <p className="text-xs text-gray-500 mb-3">
        Every story the filter flagged, what the analysis concluded, and what the rules did with it.
      </p>
      {signals.length === 0 ? (
        <div className="text-sm text-gray-500 py-6 text-center">
          No flagged news yet. Most headlines are noise and never reach this list.
        </div>
      ) : (
        <div className="space-y-3 max-h-[520px] overflow-y-auto pr-1">
          {signals.map((s) => (
            <div key={s.id} className="border-b border-line/40 pb-3 last:border-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-gray-200">{s.symbol}</span>
                {s.side !== 0 && <SideBadge side={s.side} />}
                <Badge className={cn("text-[10px]", SIGNAL_STYLE[s.status])}>
                  {SIGNAL_LABEL[s.status] || s.status.toUpperCase()}
                </Badge>
                <span className="text-xs text-gray-500">
                  conviction {s.conviction}/10{s.event_type ? ` · ${s.event_type}` : ""}
                </span>
                <span className="ml-auto text-xs text-gray-500">{when(s.created_at)}</span>
              </div>
              {s.thesis && <p className="text-sm text-gray-300 mt-1.5">{s.thesis}</p>}
              {s.reject_reason && (
                <p className="text-xs text-gray-500 mt-1">Outcome: {s.reject_reason}</p>
              )}
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

const EVENT_CLS: Record<string, string> = {
  entry: "text-pos", exit: "text-brand", error: "text-neg", brain: "text-neg",
  exit_call: "text-warn", pending: "text-warn",
};

function Feed({ events }: { events: DeskEvent[] }) {
  return (
    <Card className="mb-5">
      <div className="text-sm font-semibold text-gray-200 mb-3">Activity log</div>
      {events.length === 0 ? (
        <div className="text-sm text-gray-500 py-6 text-center">Nothing logged yet.</div>
      ) : (
        <div className="space-y-1.5 max-h-[420px] overflow-y-auto pr-1 text-sm">
          {events.map((e) => (
            <div key={e.id} className="flex gap-3">
              <span className="text-xs text-gray-500 w-28 shrink-0 pt-0.5">{when(e.ts)}</span>
              <span className={cn("text-xs uppercase w-16 shrink-0 pt-0.5",
                                  EVENT_CLS[e.kind] || "text-gray-500")}>{e.kind.replace("_", " ")}</span>
              <span className="text-gray-300 break-words min-w-0">
                {e.symbol && <span className="font-semibold text-gray-200 mr-1.5">{e.symbol}</span>}
                {e.message}
              </span>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

function WatchList({ o }: { o: DeskOverview }) {
  const rows = o.universe;
  return (
    <Card className="p-0 overflow-hidden mb-5">
      <div className="px-4 py-3 border-b border-line flex items-baseline justify-between">
        <div className="text-sm font-semibold text-gray-200">
          Watch list <span className="text-gray-500 font-normal">({rows.length})</span>
        </div>
        <div className="text-xs text-gray-500">
          {rows[0] ? `ranked ${rows[0].as_of} ET` : ""}
          {o.status.universe?.ranked_from ? ` from ${o.status.universe.ranked_from} liquid stocks` : ""}
        </div>
      </div>
      {rows.length === 0 ? (
        <div className="text-sm text-gray-500 py-8 text-center">
          No watch list yet. It is built on the first scan.
        </div>
      ) : (
        <div className="overflow-x-auto max-h-[420px] overflow-y-auto">
          <table className="w-full text-sm min-w-[720px]">
            <thead className="sticky top-0">
              <tr className="border-b border-line bg-bg-soft text-xs text-gray-500">
                <th className="text-right p-2.5 w-10">#</th>
                <th className="text-left p-2.5">Stock</th>
                <th className="text-right p-2.5">Price</th>
                <th className="text-right p-2.5">Daily move</th>
                <th className="text-right p-2.5" title="Share of the daily move that happens while the market is open, not as an overnight gap">In-session</th>
                <th className="text-right p-2.5" title="Last 5 days' volume against the 60-day norm">Volume</th>
                <th className="text-right p-2.5">Headlines 48h</th>
                <th className="text-left p-2.5">Earnings</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.symbol} className="border-b border-line/40" title={r.reason || ""}>
                  <td className="p-2.5 text-right text-gray-500">{r.rank}</td>
                  <td className="p-2.5 font-semibold text-gray-200">{r.symbol}</td>
                  <td className="p-2.5 text-right stat-num">{px(r.price)}</td>
                  <td className="p-2.5 text-right stat-num">{r.atr_pct != null ? `${r.atr_pct.toFixed(1)}%` : "—"}</td>
                  <td className="p-2.5 text-right stat-num">
                    {r.intraday_share != null ? `${Math.round(r.intraday_share * 100)}%` : "—"}
                  </td>
                  <td className="p-2.5 text-right stat-num">
                    {r.rel_volume != null ? `${r.rel_volume.toFixed(2)}x` : "—"}
                  </td>
                  <td className="p-2.5 text-right stat-num">{r.news_count ?? 0}</td>
                  <td className="p-2.5 text-gray-400">{r.earnings_date || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

// ---- rules ----------------------------------------------------------------
const RULE_GROUPS: { title: string; keys: string[] }[] = [
  { title: "Which stocks", keys: ["desk_universe_size", "desk_min_price", "desk_min_dollar_vol_m"] },
  { title: "When a trade is taken", keys: [
    "desk_min_conviction", "desk_max_signals_per_day", "desk_max_open", "desk_allow_short",
    "desk_chase_max_atr", "desk_max_spread_pct", "desk_pending_minutes", "desk_min_reward_risk"] },
  { title: "How a trade ends", keys: [
    "desk_stop_atr", "desk_target_atr", "desk_breakeven_r", "desk_quick_profit_r",
    "desk_eod_profit_r", "desk_max_hold_days", "desk_max_exit_spread_pct"] },
  { title: "Paper account", keys: ["desk_paper_capital", "desk_risk_pct", "desk_max_position_pct"] },
  { title: "Switches", keys: ["desk_enabled", "desk_telegram", "desk_telegram_use_topic",
    "desk_telegram_topic_name", "desk_telegram_chat_id"] },
];

function Rules({ settings }: { settings: Record<string, DeskSetting> }) {
  const qc = useQueryClient();
  const [draft, setDraft] = useState<Record<string, string | boolean>>({});
  const save = useMutation({
    mutationFn: () => api.deskSettingsUpdate(draft),
    onSuccess: (res) => {
      setDraft({});
      qc.invalidateQueries({ queryKey: ["deskOverview"] });
      const errs = Object.entries(res.errors || {});
      if (errs.length) window.alert(errs.map(([k, v]) => `${settings[k]?.label || k}: ${v}`).join("\n"));
    },
  });
  const dirty = Object.keys(draft).length > 0;
  return (
    <Card className="mb-5">
      <div className="flex items-center justify-between mb-1">
        <div className="text-sm font-semibold text-gray-200">The rulebook</div>
        <div className="flex items-center gap-2">
          {dirty && <Button variant="ghost" onClick={() => setDraft({})}>Discard</Button>}
          <Button disabled={!dirty || save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? <Spinner /> : null} Save changes
          </Button>
        </div>
      </div>
      <p className="text-xs text-gray-500 mb-4">
        The AI only judges the news. These fixed rules decide entry, size, stop, target and exit —
        the same way every time. R means the stop distance; +2R is a win twice the size of the risk.
        Changing a rule mid-test makes earlier and later trades hard to compare.
      </p>
      {save.error && <div className="mb-3"><ErrorBox error={save.error} /></div>}
      <div className="grid md:grid-cols-2 gap-x-8 gap-y-5">
        {RULE_GROUPS.map((g) => (
          <div key={g.title}>
            <div className="text-xs uppercase tracking-wide text-gray-500 mb-2">{g.title}</div>
            <div className="space-y-2">
              {g.keys.filter((k) => settings[k]).map((k) => {
                const s = settings[k];
                const cur = k in draft ? draft[k] : s.value;
                return (
                  <label key={k} className="flex items-center justify-between gap-3 text-sm">
                    <span className="text-gray-300">{s.label}</span>
                    {s.kind === "bool" ? (
                      <input type="checkbox" className="h-4 w-4 accent-brand" checked={Boolean(cur)}
                             onChange={(e) => setDraft({ ...draft, [k]: e.target.checked })} />
                    ) : (
                      <input
                        type={s.kind === "str" ? "text" : "number"}
                        step={s.kind === "float" ? "any" : 1}
                        min={s.min ?? undefined} max={s.max ?? undefined}
                        value={String(cur)}
                        onChange={(e) => setDraft({ ...draft, [k]: e.target.value })}
                        className={cn(
                          "w-28 rounded-md border bg-bg-soft px-2 py-1 text-right text-sm stat-num text-gray-100",
                          k in draft ? "border-brand/60" : "border-line")} />
                    )}
                  </label>
                );
              })}
            </div>
          </div>
        ))}
      </div>
    </Card>
  );
}

// ---- page -----------------------------------------------------------------
export default function SignalDeskPage() {
  const qc = useQueryClient();
  const q = useQuery({
    queryKey: ["deskOverview"], queryFn: api.deskOverview, refetchInterval: 30_000,
  });
  const refresh = () => qc.invalidateQueries({ queryKey: ["deskOverview"] });
  const scan = useMutation({ mutationFn: api.deskScan, onSuccess: () => setTimeout(refresh, 1500) });
  const rerank = useMutation({ mutationFn: api.deskUniverseRefresh, onSuccess: () => setTimeout(refresh, 70_000) });
  const close = useMutation({ mutationFn: (id: number) => api.deskCloseTrade(id), onSuccess: refresh });

  const o = q.data;
  const st = o?.stats;
  const all = st?.overall;

  return (
    <div className="max-w-6xl mx-auto">
      <PageTitle
        title="Signal Desk"
        subtitle="A local AI reads the news on a rotating list of fast-moving stocks around the clock and turns the few stories that matter into long or short paper trades with fixed entry and exit rules. No real orders are placed."
        actions={
          <>
            <Button variant="outline" disabled={rerank.isPending || !o} onClick={() => rerank.mutate()}>
              <RefreshCw className={cn("h-4 w-4", rerank.isPending && "animate-spin")} /> Re-rank watch list
            </Button>
            <Button disabled={scan.isPending || o?.status.running.news || !o} onClick={() => scan.mutate()}>
              <Radar className="h-4 w-4" /> Scan news now
            </Button>
          </>
        }
      />

      {q.error && <div className="mb-4"><ErrorBox error={q.error} /></div>}
      {(scan.error || rerank.error || close.error) && (
        <div className="mb-4"><ErrorBox error={scan.error || rerank.error || close.error} /></div>
      )}
      {q.isLoading && <Loading label="Loading the desk…" />}
      {rerank.isSuccess && (
        <div className="mb-4 text-xs text-gray-500">Re-ranking started; the list updates in about a minute.</div>
      )}

      {o && st && (
        <>
          <StatusStrip o={o} />

          <div className="flex flex-wrap gap-3 mb-5">
            <StatCard label="Paper equity" value={usd(st.equity)}
                      sub={`started at ${usd(st.start_capital)}`} />
            <StatCard label="Realized P&L" value={usd(st.realized_pnl)}
                      valueClass={pnlCls(st.realized_pnl)}
                      sub={`${st.return_pct >= 0 ? "+" : ""}${st.return_pct}% · open ${usd(st.unrealized_pnl)}`} />
            <StatCard label="Win rate" value={all?.trades ? `${all.win_rate_pct}%` : "—"}
                      sub={all?.trades ? `${all.wins} won, ${all.losses} lost` : "no closed trades yet"} />
            <StatCard label="Average result" value={all?.trades ? rFmt(all.expectancy_r) : "—"}
                      valueClass={pnlCls(all?.expectancy_r)}
                      sub="per trade, in units of risk" />
            <StatCard label="Profit factor" value={all?.profit_factor ?? "—"}
                      sub="won ÷ lost, in dollars" />
            <StatCard label="Worst drawdown" value={`${st.max_drawdown_pct}%`}
                      sub={st.avg_hold_days != null ? `avg hold ${st.avg_hold_days} days` : "from peak equity"} />
          </div>

          <EquityCurve stats={st} />

          <OpenTrades trades={o.open_trades} onClose={(id) => close.mutate(id)} closing={close.isPending} />

          <div className="grid lg:grid-cols-2 gap-5">
            <Signals signals={o.signals} />
            <div>
              <GateCard stats={st} />
              {all?.trades ? (
                <Card className="mb-5">
                  <div className="text-sm font-semibold text-gray-200 mb-3">Long vs short</div>
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="text-xs text-gray-500 border-b border-line">
                        <th className="text-left py-1.5">Side</th>
                        <th className="text-right py-1.5">Trades</th>
                        <th className="text-right py-1.5">Win rate</th>
                        <th className="text-right py-1.5">Avg result</th>
                        <th className="text-right py-1.5">P&L</th>
                      </tr>
                    </thead>
                    <tbody>
                      {([["Long", st.long], ["Short", st.short]] as const).map(([name, b]) => (
                        <tr key={name} className="border-b border-line/40">
                          <td className="py-1.5 text-gray-200">{name}</td>
                          <td className="py-1.5 text-right stat-num">{b.trades}</td>
                          <td className="py-1.5 text-right stat-num">{b.trades ? `${b.win_rate_pct}%` : "—"}</td>
                          <td className={cn("py-1.5 text-right stat-num", pnlCls(b.expectancy_r))}>
                            {b.trades ? rFmt(b.expectancy_r) : "—"}
                          </td>
                          <td className={cn("py-1.5 text-right stat-num", pnlCls(b.total_pnl))}>
                            {b.trades ? usd(b.total_pnl) : "—"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </Card>
              ) : null}
            </div>
          </div>

          <ClosedTrades trades={o.closed_trades} />
          <WatchList o={o} />
          <Feed events={o.events} />
          <Rules settings={o.settings} />
        </>
      )}

      {!q.isLoading && !o && !q.error && (
        <EmptyState icon={<Radar className="h-8 w-8" />} title="The desk has not started yet" />
      )}
    </div>
  );
}
