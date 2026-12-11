"""Signal Desk brain — the two LLM steps, run on the local DGX model.

    triage(new headlines)  one call per cycle: which stocks have genuinely new,
                           price-moving information? Everything else is noise.
    deep_read(stock)       one call per flagged stock: long, short, pass or
                           exit — with conviction and an expected move.

The model only JUDGES the news. Entries, stops, targets and exits are computed
by fixed rules in rules.py, so every trade is taken the same way and the
results are measurable.

The model's own knowledge stops in early 2025, so each prompt carries today's
date and all the facts it needs; it is told to rely on those, not on memory.
"""
from __future__ import annotations

import logging
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from ..llm.local_llm import LocalLLM

log = logging.getLogger(__name__)

# The desk is time-critical: a hung call or a busy box must cost minutes, not
# an hour. Measured on the DGX: triage 20-75 s, deep read 70-110 s.
TRIAGE_TIMEOUT_S = 300.0
DEEP_TIMEOUT_S = 420.0
GATE_TIMEOUT_S = 120.0


class TriageItem(BaseModel):
    symbol: str
    material: bool = Field(description="True only for new, specific, price-moving information")
    direction: Literal["long", "short", "none"]
    strength: int = Field(ge=1, le=10, description="How market-moving: 1 trivial, 10 transformational")
    event_type: str = Field(description="e.g. earnings, guidance, M&A, regulatory, contract, management, product, analyst, macro")
    news_ids: list[int] = Field(description="ids of the items that carry the information")
    reason: str = Field(description="One sentence")


class TriageResult(BaseModel):
    items: list[TriageItem] = Field(default_factory=list)


class Verdict(BaseModel):
    action: Literal["long", "short", "pass", "exit"]
    conviction: int = Field(ge=1, le=10)
    event_type: str
    thesis: str = Field(description="2-3 plain sentences: what happened and why price should move")
    expected_move_pct: float = Field(ge=0, le=60, description="Further move still expected from the CURRENT price, in %, as a positive number")
    already_priced: Literal["none", "partly", "mostly"]
    horizon_days: int = Field(ge=1, le=10, description="Trading days for the move to play out")
    key_risk: str
    invalidation: str = Field(description="What would prove this view wrong")


TRIAGE_RULES = """You are the news filter for a short-term trading desk (holding 1-10 days, long and short).

MATERIAL means NEW, SPECIFIC information about the company that is likely to move its share price by a meaningful amount over the next 1-10 trading days. Typical material events: earnings or guidance changes, mergers and acquisitions, regulatory or legal rulings, export bans, large contract wins or losses, product recalls or failures, executive departures, credible financing or bankruptcy news, a rating/target change from a major bank with a real argument.

NOISE (never material): opinion and prediction pieces, "X reasons to buy", listicles, "$1,000 invested" articles, shareholder class-action solicitations, recaps of old news, articles that only describe a price move that already happened without new facts, generic market wraps, and repeats of a story already covered.

Several outlets reporting the same event count as ONE event — group their ids.
Be strict: on a normal day most headlines are noise. Decide quickly; do not over-analyse."""


def _fmt_stock_line(sym: str, ctx: dict[str, Any]) -> str:
    bits = [sym]
    if ctx.get("price"):
        bits.append(f"price {ctx['price']:.2f}")
    if ctx.get("change_pct") is not None:
        bits.append(f"today {float(ctx['change_pct']):+.1f}%")
    if ctx.get("atr_pct"):
        bits.append(f"typical daily move {ctx['atr_pct']:.1f}%")
    return " | ".join(bits)


async def triage(items: list[dict[str, Any]], stock_ctx: dict[str, dict[str, Any]],
                 now_et_str: str, llm: Optional[LocalLLM] = None) -> Optional[TriageResult]:
    """Classify a batch of new headlines. None means the model was unreachable."""
    if not items:
        return TriageResult(items=[])
    llm = llm or LocalLLM(temperature=0.1, timeout=TRIAGE_TIMEOUT_S, max_retries=1,
                          gate_timeout=GATE_TIMEOUT_S)
    symbols = sorted({it["symbol"] for it in items})
    stocks = "\n".join(_fmt_stock_line(s, stock_ctx.get(s, {})) for s in symbols)
    lines = []
    for it in items:
        snippet = (it.get("snippet") or "").replace("\n", " ")[:400]
        lines.append(f"[{it['id']}] {it['symbol']} | {it.get('published_et')} ET | "
                     f"{it.get('source')} | {it.get('title')}"
                     + (f" — {snippet}" if snippet else ""))
    prompt = (
        f"{TRIAGE_RULES}\n\n"
        f"Current time: {now_et_str} US Eastern. Your training knowledge is older than "
        f"this; rely only on the items below.\n\n"
        f"STOCKS\n{stocks}\n\n"
        f"NEW ITEMS (id, symbol, time, source, headline — excerpt)\n" + "\n".join(lines) + "\n\n"
        "Return one entry for EACH symbol that appears above (material true or false). "
        "For material ones give the direction the news favours (long = price up, "
        "short = price down) and list the ids that carry it."
    )
    return await llm.invoke_structured(prompt, TriageResult)


DEEP_RULES = """You are the decision analyst on a short-term trading desk (holding 1-10 trading days, long and short). A news filter has flagged fresh news on one stock. Decide what to do.

How to judge:
- The edge must come from the NEW information below, not from a general opinion of the company.
- Ask how much of the reaction has already happened. If the price has mostly moved, the answer is "pass".
- A trade needs a clear reason for the price to keep moving over the next days: estimates must change, a risk is newly removed or newly created, or positioning is clearly wrong-footed.
- "expected_move_pct" is the FURTHER move you expect from the current price, in the trade's direction.
- Conviction 8-10 is rare: reserve it for specific, verified, clearly one-sided news. Ambiguous or mixed news is 5 or lower. A two-sided story is "pass".
- If a position is already open (shown below) and this news breaks its thesis, answer "exit".
- "pass" is the correct and most common answer. Do not force a trade."""


def _closes_line(bars: list[dict]) -> str:
    tail = bars[-20:]
    return ", ".join(f"{b['date'][5:]} {float(b['close']):.2f}" for b in tail)


async def deep_read(symbol: str, trigger_items: list[dict[str, Any]],
                    recent_headlines: list[dict[str, Any]], ctx: dict[str, Any],
                    now_et_str: str, llm: Optional[LocalLLM] = None) -> Optional[Verdict]:
    """Full decision for one stock. None means the model was unreachable."""
    llm = llm or LocalLLM(temperature=0.2, timeout=DEEP_TIMEOUT_S, max_retries=1,
                          gate_timeout=GATE_TIMEOUT_S)
    trig = "\n".join(
        f"- [{it.get('published_et')} ET, {it.get('source')}] {it.get('title')}\n"
        f"  {(it.get('snippet') or '(no excerpt)').replace(chr(10), ' ')[:1200]}"
        for it in trigger_items)
    older = "\n".join(
        f"- [{h.get('published_et')}] {h.get('title')}" for h in recent_headlines[:15]
    ) or "(none on file)"
    pos = ctx.get("position")
    pos_line = ("none" if not pos else
                f"{'LONG' if pos['side'] > 0 else 'SHORT'} {pos['qty']} shares from "
                f"{pos['entry_price']:.2f}; thesis at entry: {pos.get('thesis') or 'n/a'}")
    facts = [
        f"Stock: {symbol}",
        f"Current price: {ctx.get('price')}",
        f"Previous regular close: {ctx.get('prev_close')}",
        f"Price just before this news: {ctx.get('ref_price')}",
        f"Move since the news: {ctx.get('moved_pct'):+.2f}%" if ctx.get("moved_pct") is not None else "",
        (f"Typical daily move (ATR): {ctx['atr_pct']:.2f}% (${ctx['atr']:.2f})"
         if ctx.get("atr") and ctx.get("atr_pct") is not None else ""),
        f"Market session now: {ctx.get('session')}",
        f"Next earnings date: {ctx.get('earnings_next') or 'not within 2 weeks'}",
        f"Last earnings reported: {ctx.get('earnings_last') or 'not within the past week'}",
        f"Short selling allowed: {'yes' if ctx.get('allow_short') else 'no — answer long, pass or exit only'}",
        f"Open paper position: {pos_line}",
    ]
    prompt = (
        f"{DEEP_RULES}\n\n"
        f"Current time: {now_et_str} US Eastern. Your training knowledge is older than this; "
        f"treat the facts below as the truth about today.\n\n"
        "FACTS\n" + "\n".join(f for f in facts if f) + "\n\n"
        f"LAST 20 DAILY CLOSES\n{_closes_line(ctx.get('bars') or [])}\n\n"
        f"THE NEW INFORMATION\n{trig}\n\n"
        f"EARLIER HEADLINES ON THIS STOCK (context only — may already be priced)\n{older}\n\n"
        + (f"THE DESK'S EARLIER DECISIONS ON THIS STOCK TODAY\n{ctx['earlier_calls']}\n"
           "If the item above is the same event reported again, it is not new "
           "information — do not change the decision because of it.\n\n"
           if ctx.get("earlier_calls") else "") +
        "Give your decision."
    )
    return await llm.invoke_structured(prompt, Verdict)
