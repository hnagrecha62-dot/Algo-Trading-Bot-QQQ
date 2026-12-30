"""
market_brain.py — AI-adaptive decision layer for the QQQ scalper.

Pipeline (called once per candidate signal via MarketBrain.analyze()):
  1. Cooldown Check
  2. IV Analyzer       (realized-vol proxy, native buffer, no yfinance)
  3. Regime Detector   (TRENDING/CHOPPY/FLAT, native buffer, no yfinance)
  4. Direction Filter  (native buffer day-change)
  5. Recent-Loss Check
  6. Risk Manager      (daily/weekly loss limits, drawdown kill switch,
                        equity-based position sizing)
  7. Claude Judgment Layer (optional, budget-capped, advisory-only --
                        can only SKIP or tighten the stop-loss, never
                        override a deterministic SKIP)

The Trailing Stop Manager lives in scalper.py and is deliberately NOT
part of this module -- it reacts to every price tick and must never be
gated by an LLM call.
"""

import asyncio
import json
import math
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

G = "\033[92m"; R = "\033[91m"
Y = "\033[93m"; W = "\033[1m"; X = "\033[0m"

SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
STATE_FILE  = os.path.join(SCRIPT_DIR, "brain_state.json")

STARTING_CAPITAL = 500     # should match scalper.py CAPITAL -- fallback
                            # only, overwritten by get_account_equity()
                            # at startup once connected live.


def pr(msg, col=X):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"  {col}[BRAIN] {msg}{X}")


def _week_start() -> date:
    today = date.today()
    return today - timedelta(days=today.weekday())


# ─────────────────────────────────────────
# THRESHOLDS — tune these
# ─────────────────────────────────────────

IV_LOW          = 15
IV_MEDIUM       = 25
IV_HIGH         = 35
IV_SL_SKIP      = 50       # skip entirely above this
IV_SL_TIGHT     = 0.15
IV_SL_NORMAL    = 0.20
IV_SL_WIDE      = 0.25

REGIME_LOOKBACK_MIN   = 30
REGIME_CHOP_THRESHOLD = 0.15   # range_pct below this = FLAT

COOLDOWN_LOSSES  = 2
COOLDOWN_MINUTES = 60

MAX_DAILY_LOSS_PCT  = 0.10
MAX_WEEKLY_LOSS_PCT = 0.20
MAX_DRAWDOWN_PCT    = 0.30
RISK_PER_TRADE_PCT  = 0.03
MAX_CONTRACTS_HARD_CAP = 5


# ─────────────────────────────────────────
# MARKET CONDITIONS
# ─────────────────────────────────────────

@dataclass
class MarketConditions:
    iv: float = 0.0
    regime: str = "UNKNOWN"
    day_change: float = 0.0
    recommended_sl: float = IV_SL_NORMAL
    recommended_contracts: int = 1
    can_trade: bool = False
    skip_reason: str = ""
    ai_decision: str = ""
    ai_reasoning: str = ""


# ─────────────────────────────────────────
# IV ANALYZER — native Tastytrade only, no yfinance.
#
# Tastytrade's documented SDK surface (get_balances/get_history/
# get_positions/ATM option lookup) does not expose greeks/IV directly,
# so true "implied" vol from an options chain isn't available natively.
# Instead this computes REALIZED volatility (annualized stdev of
# minute-to-minute returns) from the live DXLink price buffer as the
# fear/chop proxy. It's not the same number as options-chain IV, but
# it's live, native, instant, and free of yfinance — and it feeds the
# same "how jumpy is the market right now" role in the pipeline.
# ─────────────────────────────────────────

def get_current_iv(buffer=None) -> float:
    """
    Realized-volatility proxy computed from the native price buffer.
    Returns an annualized % figure comparable in scale to IV (e.g.
    22.5 = 22.5%). Returns 0.0 if the buffer doesn't have enough
    ticks yet (e.g. just after startup) -- caller falls back to VIX.
    """
    if buffer is None:
        return 0.0
    bars = buffer.one_minute_bars(minutes=30)
    if len(bars) < 5:
        return 0.0
    closes = [(b["low"] + b["high"]) / 2 for b in bars]
    rets = []
    for i in range(1, len(closes)):
        if closes[i-1] > 0:
            rets.append((closes[i] - closes[i-1]) / closes[i-1])
    if len(rets) < 4:
        return 0.0
    mean = sum(rets) / len(rets)
    var  = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    stdev_1min = math.sqrt(var)
    # annualize: sqrt(minutes per trading year) ~= sqrt(252 * 390)
    annualized = stdev_1min * math.sqrt(252 * 390)
    return round(annualized * 100, 1)


def get_vix() -> float:
    """
    No native Tastytrade VIX feed is wired up yet -- this is a
    placeholder fallback only used when the realized-vol proxy above
    can't be computed (buffer still warming up). Returns 0.0, which
    callers treat as "no reading available" rather than a real number.
    """
    return 0.0


# ─────────────────────────────────────────
# REGIME DETECTOR — native Tastytrade only, no yfinance.
# Uses the same live DXLink price buffer as everything else.
# ─────────────────────────────────────────

def detect_regime(buffer=None) -> dict:
    """
    Detect if market is trending, choppy, or volatile, computed
    entirely from the in-memory native price buffer (tasty_data.
    PriceBuffer.one_minute_bars) -- no network call, no yfinance.

    TRENDING:  price moving consistently in one direction
               good for trading

    CHOPPY:    price oscillating up and down, no clear direction
               bad for trading — stop losses get hit randomly

    VOLATILE:  large fast moves in both directions
               high IV, wide swings
               adjust SL or skip
    """
    if buffer is None:
        return {"regime": "UNKNOWN", "range_pct": 0, "trend_strength": 0}

    bars = buffer.one_minute_bars(minutes=REGIME_LOOKBACK_MIN)
    if len(bars) < REGIME_LOOKBACK_MIN:
        return {"regime": "UNKNOWN", "range_pct": 0, "trend_strength": 0}

    try:
        highs  = [b["high"] for b in bars]
        lows   = [b["low"] for b in bars]
        closes = [(b["low"] + b["high"]) / 2 for b in bars]

        high   = max(highs)
        low    = min(lows)
        open_  = closes[0]
        close_ = closes[-1]

        range_pct = (high - low) / open_ * 100 if open_ > 0 else 0
        net_move  = abs(close_ - open_) / open_ * 100 if open_ > 0 else 0
        trend_str = net_move / range_pct if range_pct > 0 else 0
        direction = "UP" if close_ > open_ else "DOWN"

        changes = 0
        for i in range(1, len(closes)):
            prev_close = closes[i-1]
            curr_close = closes[i]
            if i > 1:
                prev_prev = closes[i-2]
                if (curr_close > prev_close) != (prev_close > prev_prev):
                    changes += 1

        if range_pct < REGIME_CHOP_THRESHOLD:
            regime = "FLAT"
        elif trend_str > 0.60:
            regime = "TRENDING"
        elif trend_str > 0.35:
            regime = "WEAK_TREND"
        else:
            regime = "CHOPPY"

        return {
            "regime": regime,
            "range_pct": round(range_pct, 3),
            "net_move": round(net_move, 3),
            "trend_strength": round(trend_str, 2),
            "direction": direction,
            "reversals": changes,
        }

    except Exception as e:
        pr(f"Regime detection error: {e}", Y)
        return {"regime": "UNKNOWN", "range_pct": 0, "trend_strength": 0}


# ─────────────────────────────────────────
# UT BOT SIGNAL — optional entry filter, native buffer only.
#
# Port of the popular "UT Bot Alerts" Pine Script (ATR trailing-stop
# trend follower, same family as a Chandelier Exit): keeps a trailing
# stop line off price using key_value * ATR, and fires a signal when
# price crosses that line. It captures the START of a real trend move
# well, but it's a LAGGING trend-follower -- in a choppy/sideways
# session it whipsaws with false crossovers. That's exactly the
# failure mode detect_regime() above already exists to catch, so this
# is deliberately NOT used as a standalone replacement for the speed
# scanner. scalper.py only calls this during a configured time window
# (e.g. the first couple hours after open, when real trend moves are
# more likely) AND only when detect_regime() already says the market
# is trending -- see UT_BOT_* constants in scalper.py.
#
# One disclosed approximation: true ATR uses gaps (high/low vs prior
# close); the native minute-bar buffer here doesn't carry a distinct
# "prior close" per bar the way exchange OHLC data would, so True
# Range is approximated as high-low per bar. Close enough for a
# 1-minute underlying feed, but it's not identical to TradingView's
# number.
# ─────────────────────────────────────────

UT_BOT_KEY_VALUE  = 1     # sensitivity, matches the Pine script's default
UT_BOT_ATR_PERIOD = 10    # ATR lookback in 1-minute bars


def ut_bot_signal(buffer=None, key_value: float = UT_BOT_KEY_VALUE,
                   atr_period: int = UT_BOT_ATR_PERIOD) -> Optional[dict]:
    """
    Returns {"direction": "CALL"/"PUT", "current": price} if price just
    crossed the ATR trailing-stop line on the latest bar, else None.
    Pure in-memory computation off buffer.one_minute_bars() -- no
    network call, native Tastytrade data only.
    """
    if buffer is None:
        return None

    bars = buffer.one_minute_bars(minutes=atr_period + 15)
    if len(bars) < atr_period + 2:
        return None   # not enough history yet (buffer still warming up)

    highs  = [b["high"] for b in bars]
    lows   = [b["low"] for b in bars]
    closes = [(b["low"] + b["high"]) / 2 for b in bars]
    trs    = [highs[i] - lows[i] for i in range(len(bars))]

    atr = [None] * len(bars)
    for i in range(atr_period - 1, len(bars)):
        atr[i] = sum(trs[i - atr_period + 1:i + 1]) / atr_period

    stop = [0.0] * len(bars)
    for i in range(len(bars)):
        if atr[i] is None:
            continue
        src       = closes[i]
        n_loss    = key_value * atr[i]
        prev_stop = stop[i - 1] if i > 0 else 0.0
        prev_src  = closes[i - 1] if i > 0 else src

        if src > prev_stop and prev_src > prev_stop:
            stop[i] = max(prev_stop, src - n_loss)
        elif src < prev_stop and prev_src < prev_stop:
            stop[i] = min(prev_stop, src + n_loss)
        elif src > prev_stop:
            stop[i] = src - n_loss
        else:
            stop[i] = src + n_loss

    if atr[-1] is None or atr[-2] is None:
        return None

    # ema(src, 1) in the original Pine script is just src (length-1 EMA
    # has alpha=1) -- so "crossover(ema, stop)" reduces to src crossing
    # the trailing-stop line directly.
    prev_src, prev_stop = closes[-2], stop[-2]
    cur_src,  cur_stop  = closes[-1], stop[-1]

    if prev_src <= prev_stop and cur_src > cur_stop:
        return {"direction": "CALL", "current": cur_src, "trigger": "UT_BOT"}
    if prev_src >= prev_stop and cur_src < cur_stop:
        return {"direction": "PUT", "current": cur_src, "trigger": "UT_BOT"}
    return None


# ─────────────────────────────────────────
# RISK MANAGER — daily/weekly loss limits, drawdown kill switch,
#                equity-based position sizing
# ─────────────────────────────────────────

@dataclass
class RiskState:
    equity:            float = STARTING_CAPITAL
    peak_equity:       float = STARTING_CAPITAL
    day:               str   = field(default_factory=lambda: str(date.today()))
    day_start_equity:  float = STARTING_CAPITAL
    day_pnl:           float = 0.0
    week_start:        str   = field(default_factory=lambda: str(_week_start()))
    week_start_equity: float = STARTING_CAPITAL
    week_pnl:          float = 0.0
    last_result:       str   = ""    # "WIN" / "LOSS" / ""
    kill_switch:       bool  = False
    kill_reason:       str   = ""
    claude_calls_today:     int   = 0
    claude_cost_usd_today:  float = 0.0


def load_risk_state() -> RiskState:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return RiskState(**json.load(f))
        except Exception as e:
            pr(f"Risk state file unreadable ({e}) — starting fresh", Y)
    return RiskState()


def save_risk_state(state: RiskState):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state.__dict__, f, indent=2)
    except Exception as e:
        pr(f"Could not save risk state: {e}", Y)


def roll_risk_periods(state: RiskState) -> RiskState:
    """Reset day/week counters when the calendar rolls over."""
    today = str(date.today())
    if state.day != today:
        pr(f"New day — resetting daily P&L (was {state.day_pnl:+.2f})", Y)
        state.day = today
        state.day_start_equity = state.equity
        state.day_pnl = 0.0
        state.claude_calls_today = 0
        state.claude_cost_usd_today = 0.0

    wk = str(_week_start())
    if state.week_start != wk:
        pr(f"New week — resetting weekly P&L (was {state.week_pnl:+.2f})", Y)
        state.week_start = wk
        state.week_start_equity = state.equity
        state.week_pnl = 0.0

    return state


def check_risk_limits(state: RiskState) -> tuple:
    """Returns (allowed: bool, reason: str). Checked as one gate in analyze()."""
    if state.kill_switch:
        return False, f"Kill switch active: {state.kill_reason}"

    if state.peak_equity > 0:
        dd = (state.peak_equity - state.equity) / state.peak_equity
        if dd >= MAX_DRAWDOWN_PCT:
            state.kill_switch = True
            state.kill_reason = (f"Drawdown {dd*100:.1f}% >= "
                                  f"{MAX_DRAWDOWN_PCT*100:.0f}% from peak "
                                  f"${state.peak_equity:.2f}")
            return False, f"Kill switch active: {state.kill_reason}"

    if state.day_start_equity > 0:
        day_loss_pct = -state.day_pnl / state.day_start_equity
        if day_loss_pct >= MAX_DAILY_LOSS_PCT:
            return False, (f"Daily loss limit hit: {day_loss_pct*100:.1f}% "
                            f"(max {MAX_DAILY_LOSS_PCT*100:.0f}%)")

    if state.week_start_equity > 0:
        week_loss_pct = -state.week_pnl / state.week_start_equity
        if week_loss_pct >= MAX_WEEKLY_LOSS_PCT:
            return False, (f"Weekly loss limit hit: {week_loss_pct*100:.1f}% "
                            f"(max {MAX_WEEKLY_LOSS_PCT*100:.0f}%)")

    return True, ""


def position_size(equity: float, premium: float, stop_loss_pct: float,
                   after_loss: bool = False) -> int:
    """Risk-based contract sizing: risk RISK_PER_TRADE_PCT of equity per
    trade, scaled down further after a loss, capped by hard contract max."""
    if premium <= 0 or equity <= 0:
        return 1

    risk_dollars = equity * RISK_PER_TRADE_PCT
    if after_loss:
        risk_dollars *= 0.5   # de-risk after a loss

    per_contract_risk = premium * 100 * stop_loss_pct
    if per_contract_risk <= 0:
        return 1

    contracts = max(1, int(risk_dollars / per_contract_risk))
    return min(contracts, MAX_CONTRACTS_HARD_CAP)


# ─────────────────────────────────────────
# CLAUDE AI JUDGMENT (optional advisory overlay)
# ─────────────────────────────────────────
#
# Design: ONE consolidated call per qualifying candidate signal, after
# every deterministic gate above has already passed -- not one call
# per pipeline node (too slow/expensive) and not zero calls. This call
# can only make a trade MORE conservative -- SKIP it or shrink the
# stop-loss. It is never able to override a SKIP that the deterministic
# checks above already decided, and it never runs at all unless every
# deterministic gate (cooldown, IV, regime, direction, risk manager)
# already said the trade is fine.

USE_CLAUDE_AI = False   # off by default; flip on once ANTHROPIC_API_KEY is set
CLAUDE_MODEL  = "claude-sonnet-4-6"
CLAUDE_MAX_TOKENS   = 200
CLAUDE_TIMEOUT_SECS = 10

MAX_CLAUDE_CALLS_PER_DAY    = 30
MAX_CLAUDE_COST_PER_DAY_USD = 5.00
EST_COST_PER_CALL_USD       = 0.02

JUDGMENT_TOOL = {
    "name": "trade_judgment",
    "description": (
        "Render a judgment on whether to take this already-qualified "
        "options trade, or to make it more conservative."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["TRADE", "SKIP", "REDUCE_SIZE"],
                "description": "TRADE = proceed as-is. SKIP = do not take "
                               "this trade. REDUCE_SIZE = proceed but "
                               "tighten the stop-loss.",
            },
            "reasoning": {
                "type": "string",
                "description": "One short sentence explaining the decision.",
            },
            "suggested_sl": {
                "type": "number",
                "description": "Suggested stop-loss as a fraction (e.g. "
                                "0.15 for 15%). Only used if decision is "
                                "TRADE or REDUCE_SIZE, and only ever "
                                "tightens (never widens) the deterministic "
                                "stop-loss already computed.",
            },
        },
        "required": ["decision", "reasoning", "suggested_sl"],
    },
}


def check_claude_budget(state: "RiskState") -> tuple:
    """Returns (ok: bool, reason: str). Checked before every Claude call."""
    if state.claude_calls_today >= MAX_CLAUDE_CALLS_PER_DAY:
        return False, f"Daily call cap reached ({MAX_CLAUDE_CALLS_PER_DAY})"
    if state.claude_cost_usd_today >= MAX_CLAUDE_COST_PER_DAY_USD:
        return False, f"Daily cost cap reached (${MAX_CLAUDE_COST_PER_DAY_USD:.2f})"
    return True, ""


async def ask_trade_judgment(conditions: dict, signal: dict, deterministic_sl: float) -> dict:
    """
    Makes one structured Anthropic API call (tool-use forced output,
    not free-text parsing) asking whether to proceed with an
    already-qualified trade. Gracefully defers to the deterministic
    checks (returns decision=TRADE) if USE_CLAUDE_AI is off, the API
    key is missing, the call times out, fails, or returns no tool_use
    block -- this layer should never be a single point of failure that
    blocks trading.
    """
    default = {"decision": "TRADE", "reasoning": "AI layer inactive — "
               "deferring to deterministic checks.",
               "suggested_sl": deterministic_sl, "error": None}

    if not USE_CLAUDE_AI:
        return default

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return {**default, "error": "ANTHROPIC_API_KEY not set"}

    try:
        import httpx
        prompt = (
            f"A trading signal has already passed every deterministic "
            f"safety check (cooldown, IV, regime, direction, risk "
            f"manager). Market conditions: {json.dumps(conditions)}. "
            f"Signal: {json.dumps(signal)}. Deterministic stop-loss: "
            f"{deterministic_sl*100:.0f}%. You may only SKIP this trade "
            f"or tighten (never widen) the stop-loss."
        )
        async with httpx.AsyncClient(timeout=CLAUDE_TIMEOUT_SECS) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": CLAUDE_MODEL,
                    "max_tokens": CLAUDE_MAX_TOKENS,
                    "tools": [JUDGMENT_TOOL],
                    "tool_choice": {"type": "tool", "name": "trade_judgment"},
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
        resp.raise_for_status()
        data = resp.json()

        tool_use = next(
            (b for b in data.get("content", []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_use:
            return {**default, "error": "no tool_use block in response"}

        result = tool_use["input"]
        decision = result.get("decision", "TRADE")
        suggested_sl = float(result.get("suggested_sl", deterministic_sl))
        if decision in ("TRADE", "REDUCE_SIZE"):
            # Can only tighten, never widen, the deterministic stop-loss.
            suggested_sl = min(suggested_sl, deterministic_sl)

        return {
            "decision": decision,
            "reasoning": result.get("reasoning", ""),
            "suggested_sl": suggested_sl,
            "error": None,
        }

    except Exception as e:
        return {**default, "error": str(e)}


# ─────────────────────────────────────────
# MAIN BRAIN CLASS
# ─────────────────────────────────────────

class MarketBrain:
    """
    Main AI decision engine.
    Call analyze() before every trade.
    It returns MarketConditions with trade permission and adjusted SL.
    """

    def __init__(self, price_buffer=None):
        self.recent_losses    = []    # timestamps of recent losses
        self.cooldown_until   = None  # cooldown end time
        self.conditions_cache = None  # cached conditions
        self.cache_time       = None  # when cache was built
        self.cache_ttl_secs   = 120   # refresh every 2 minutes
        # Risk manager state — persists across restarts
        self.risk = roll_risk_periods(load_risk_state())
        # Native Tastytrade price buffer (tasty_data.PriceBuffer). Set at
        # construction or later (scalper.py wires this in once it creates
        # its own stream) -- IV/regime read from this, never from yfinance.
        self.price_buffer = price_buffer

    def record_loss(self, pnl: float = None):
        """Call this when a trade closes with a loss. Pass pnl (negative $) to
        also update the risk manager's equity/drawdown tracking."""
        now = datetime.now()
        self.recent_losses.append(now)
        cutoff = now - timedelta(hours=1)
        self.recent_losses = [t for t in self.recent_losses if t > cutoff]

        if len(self.recent_losses) >= COOLDOWN_LOSSES:
            self.cooldown_until = now + timedelta(minutes=COOLDOWN_MINUTES)
            pr(f"COOLDOWN ACTIVATED — {COOLDOWN_LOSSES} losses in 1 hour", R)
            pr(f"Resuming at {self.cooldown_until.strftime('%H:%M')}", Y)

        if pnl is not None:
            self._update_risk_state(pnl, "LOSS")

    def record_win(self, pnl: float = None):
        """Call this when a trade closes with a profit. Pass pnl (positive $) to
        also update the risk manager's equity/drawdown tracking."""
        pr("Win recorded — monitoring loss count", G)
        if pnl is not None:
            self._update_risk_state(pnl, "WIN")

    def _update_risk_state(self, pnl: float, result: str):
        s = roll_risk_periods(self.risk)
        s.equity += pnl
        s.day_pnl += pnl
        s.week_pnl += pnl
        s.peak_equity = max(s.peak_equity, s.equity)
        s.last_result = result

        col = G if pnl >= 0 else R
        pr(f"Risk: {col}${pnl:+.2f}{X} | Equity: ${s.equity:.2f} | "
           f"Day: ${s.day_pnl:+.2f} | Week: ${s.week_pnl:+.2f}", col)

        if pnl < 0 and s.peak_equity > 0 and not s.kill_switch:
            dd = (s.peak_equity - s.equity) / s.peak_equity
            if dd >= MAX_DRAWDOWN_PCT:
                s.kill_switch = True
                s.kill_reason = (f"Drawdown {dd*100:.1f}% >= "
                                  f"{MAX_DRAWDOWN_PCT*100:.0f}% from peak "
                                  f"${s.peak_equity:.2f}")
                pr(f"KILL SWITCH TRIGGERED: {s.kill_reason}", R)

        self.risk = s
        save_risk_state(s)

    def is_in_cooldown(self) -> tuple:
        """Check if bot is in cooldown. Returns (in_cooldown, reason)."""
        if self.cooldown_until and datetime.now() < self.cooldown_until:
            remaining = (self.cooldown_until - datetime.now()).seconds // 60
            return True, f"Cooldown: {remaining} min remaining after {COOLDOWN_LOSSES} losses"
        return False, ""

    async def analyze(self, signal: dict = None) -> MarketConditions:
        """
        Full market analysis before a trade.
        Returns MarketConditions with trade permission and adjusted SL.

        signal: optional dict with {symbol, direction, speed, premium}
        """
        now = datetime.now()

        if (self.conditions_cache and self.cache_time and
                (now - self.cache_time).seconds < self.cache_ttl_secs):
            cond = self.conditions_cache
            in_cd, cd_reason = self.is_in_cooldown()
            if in_cd:
                cond.can_trade   = False
                cond.skip_reason = cd_reason
            return cond

        pr("Analyzing market conditions...", Y)
        cond = MarketConditions()

        # ── 1. CHECK COOLDOWN ────────────────────────────────
        in_cd, cd_reason = self.is_in_cooldown()
        if in_cd:
            cond.can_trade   = False
            cond.skip_reason = cd_reason
            pr(f"In cooldown: {cd_reason}", R)
            return cond

        # ── 2. GET IV ────────────────────────────────────────
        cond.iv  = get_current_iv(self.price_buffer)
        vix      = get_vix()
        effective_iv = cond.iv if cond.iv > 0 else vix
        pr(f"IV: {cond.iv:.0f}% | VIX: {vix:.1f}", Y)

        if effective_iv > IV_SL_SKIP:
            cond.can_trade   = False
            cond.skip_reason = f"IV too high ({effective_iv:.0f}% > {IV_SL_SKIP}%)"
            pr(f"SKIP: {cond.skip_reason}", R)
            return cond

        if effective_iv < IV_LOW:
            cond.recommended_sl = IV_SL_TIGHT
            pr(f"Low IV — tight SL: {IV_SL_TIGHT*100:.0f}%", G)
        elif effective_iv < IV_MEDIUM:
            cond.recommended_sl = IV_SL_NORMAL
            pr(f"Medium IV — normal SL: {IV_SL_NORMAL*100:.0f}%", G)
        elif effective_iv < IV_HIGH:
            cond.recommended_sl = IV_SL_WIDE
            pr(f"High IV — wide SL: {IV_SL_WIDE*100:.0f}%", Y)
        else:
            cond.recommended_sl = IV_SL_WIDE
            pr(f"Very high IV — wide SL: {IV_SL_WIDE*100:.0f}%", Y)

        # ── 3. DETECT REGIME ─────────────────────────────────
        regime_data = detect_regime(self.price_buffer)
        cond.regime = regime_data.get("regime", "UNKNOWN")

        pr(f"Regime: {cond.regime} | "
           f"Range: {regime_data.get('range_pct', 0):.2f}% | "
           f"Trend: {regime_data.get('trend_strength', 0):.2f}", Y)

        if cond.regime == "CHOPPY":
            cond.can_trade   = False
            cond.skip_reason = "Choppy market — stop losses get hit randomly"
            pr(f"SKIP: {cond.skip_reason}", R)
            self.conditions_cache = cond
            self.cache_time       = now
            return cond

        if cond.regime == "FLAT":
            cond.can_trade   = False
            cond.skip_reason = "Market flat — no momentum to trade"
            pr(f"SKIP: {cond.skip_reason}", R)
            self.conditions_cache = cond
            self.cache_time       = now
            return cond

        # ── 4. GET DAY + HOUR DIRECTION ──────────────────────
        # Native: day_change = latest tick vs the oldest tick still in the
        # buffer today (buffer holds up to max_age_secs of history). Not a
        # true prior-session close, but it's live, instant, and yfinance-free;
        # good enough as a "which way is today leaning" signal for the filter.
        if self.price_buffer is not None and self.price_buffer.ticks:
            oldest_price = self.price_buffer.ticks[0][1]
            latest_price = self.price_buffer.last_price()
            if oldest_price > 0:
                cond.day_change = (latest_price - oldest_price) / oldest_price * 100

        # ── 5. DIRECTION FILTER ──────────────────────────────
        recent_1h = len(self.recent_losses)
        if signal:
            direction  = signal.get("direction", "")
            day_change = cond.day_change
            if direction == "CALL" and day_change < -0.5:
                cond.can_trade   = False
                cond.skip_reason = f"Fighting downtrend (day {day_change:+.2f}%)"
                pr(f"SKIP: {cond.skip_reason}", R)
                self.conditions_cache = cond
                self.cache_time       = now
                return cond
            if direction == "PUT" and day_change > 0.5:
                cond.can_trade   = False
                cond.skip_reason = f"Fighting uptrend (day {day_change:+.2f}%)"
                pr(f"SKIP: {cond.skip_reason}", R)
                self.conditions_cache = cond
                self.cache_time       = now
                return cond

        # ── 6. RECENT LOSS CHECK ─────────────────────────────
        pr(f"Recent losses (1h): {recent_1h}/{COOLDOWN_LOSSES}", Y)

        # ── 7. RISK MANAGER ───────────────────────────────────
        self.risk = roll_risk_periods(self.risk)
        allowed, reason = check_risk_limits(self.risk)
        if not allowed:
            cond.can_trade   = False
            cond.skip_reason = reason
            pr(f"SKIP: {reason}", R)
            self.conditions_cache = cond
            self.cache_time       = now
            return cond

        if signal and signal.get("premium", 0) > 0:
            cond.recommended_contracts = position_size(
                equity        = self.risk.equity,
                premium       = signal["premium"],
                stop_loss_pct = cond.recommended_sl,
                after_loss    = (self.risk.last_result == "LOSS"),
            )
            pr(f"Risk sizing: {cond.recommended_contracts} contracts "
               f"(equity ${self.risk.equity:.2f})", Y)

        # ── 8. CLAUDE AI DECISION (optional) ─────────────────
        if USE_CLAUDE_AI and signal:
            conditions_dict = {
                "iv":           cond.iv,
                "vix":          vix,
                "regime":       cond.regime,
                "day_change":   cond.day_change,
                "range_pct":    regime_data.get("range_pct", 0),
                "trend_strength": regime_data.get("trend_strength", 0),
                "reversals":    regime_data.get("reversals", 0),
                "recent_losses": recent_1h,
            }

            budget_ok, budget_reason = check_claude_budget(self.risk)
            if not budget_ok:
                pr(f"Claude AI skipped (budget): {budget_reason}", Y)
            else:
                result = await ask_trade_judgment(
                    conditions_dict, signal, cond.recommended_sl
                )
                ai_dec    = result["decision"]
                ai_reason = result["reasoning"]
                ai_sl     = result["suggested_sl"]

                if not result.get("error"):
                    self.risk.claude_calls_today    += 1
                    self.risk.claude_cost_usd_today += EST_COST_PER_CALL_USD
                    save_risk_state(self.risk)

                cond.ai_decision  = ai_dec
                cond.ai_reasoning = ai_reason

                pr(f"Claude AI: {ai_dec} — {ai_reason}", Y)

                if ai_dec == "SKIP":
                    cond.can_trade   = False
                    cond.skip_reason = f"AI: {ai_reason}"
                    self.conditions_cache = cond
                    self.cache_time       = now
                    return cond
                elif ai_dec == "REDUCE_SIZE":
                    cond.recommended_sl = min(ai_sl, cond.recommended_sl)
                    pr(f"AI suggests reduced size, SL: {cond.recommended_sl*100:.0f}%", Y)

        # ── ALL CHECKS PASSED ────────────────────────────────
        cond.can_trade = True
        pr(f"TRADE OK — SL: {cond.recommended_sl*100:.0f}% | "
           f"Regime: {cond.regime}", G)

        self.conditions_cache = cond
        self.cache_time       = now
        return cond

    def print_dashboard(self):
        s = self.risk
        col = R if s.kill_switch else G
        print(f"  {'─'*55}")
        print(f"  {W}RISK MANAGER{X}")
        print(f"  Equity: ${s.equity:.2f} | Peak: ${s.peak_equity:.2f} | "
              f"{col}{'KILL SWITCH' if s.kill_switch else 'Active'}{X}")
        print(f"  Day P&L: ${s.day_pnl:+.2f} | Week P&L: ${s.week_pnl:+.2f}")
        print(f"  Claude calls today: {s.claude_calls_today}/{MAX_CLAUDE_CALLS_PER_DAY} | "
              f"Est. cost: ${s.claude_cost_usd_today:.2f}/${MAX_CLAUDE_COST_PER_DAY_USD:.2f}")
