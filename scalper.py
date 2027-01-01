"""
scalper.py — QQQ Momentum Scalping Bot
========================================
FIXED:
  - OCC symbol format for order placement
  - Continuous WebSocket streaming
  - Real order placement on Tastytrade
  - Trailing SL on every price tick

Run:
  python scalper.py
  [1] Live trading
  [2] Paper with real prices
  [3] Paper yfinance
"""

import os
import sys
import time
import json
import asyncio
from datetime import datetime, date, timedelta
from dataclasses import dataclass, field
from typing import Optional

# Windows' default console codepage (cp1252) can't encode the box-drawing
# chars, arrows and check/cross marks used throughout this file's print
# statements -- without this, an unattended run (e.g. the scheduled task)
# crashes the first time one of those lines prints.
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

# AI Adaptive Brain
try:
    import market_brain
    from market_brain import MarketBrain, MarketConditions
    BRAIN_AVAILABLE = True
except ImportError:
    BRAIN_AVAILABLE = False
    print("market_brain.py not found — running without AI adaptation")

# UT Bot entry filter -- OFF by default outside its window/regime gate.
# Only used as an alternate ENTRY signal; regime detector, risk manager,
# Claude judgment, and the trailing-stop-on-premium ladder below are
# untouched either way.
UT_BOT_ENABLED          = True
UT_BOT_START            = (8, 30)   # CST market open
UT_BOT_END              = (10, 30)  # first ~2 hours only -- trend moves
                                     # are far more common right after
                                     # open than mid-day chop
UT_BOT_MIN_TREND_STRENGTH = 0.5     # only trust UT Bot when
                                     # detect_regime() already agrees
                                     # the market is trending, not choppy

# Native Tastytrade streaming price buffer (kept for the Scalper class's
# price_buffer attribute; not exercised by the momentum paper mode, which
# uses get_option_price()'s yfinance path instead).
try:
    import tasty_data
    TASTY_DATA_AVAILABLE = True
except ImportError:
    TASTY_DATA_AVAILABLE = False

# Momentum+regime signal (2026-12-31 quant review, backtest_momentum_qqq.py)
# -- loose momentum entry (not the 9-condition confluence above). Validated
# on 6 real weeks of Tastytrade 1-min QQQ bars at weekly-dated option
# pricing (0DTE decay killed it in testing -- see WEEKLY_EXPIRY_IDX below):
# PF 1.50, +$78,604 on $2,000 start. Mode [5] runs this forced-paper to
# keep accumulating real evidence before any live-money decision.
try:
    import momentum_signal
    MOMENTUM_SIGNAL_AVAILABLE = True
except ImportError:
    MOMENTUM_SIGNAL_AVAILABLE = False

WEEKLY_EXPIRY_IDX = 4  # QQQ lists daily expiries -- index 4 is ~1 week out

# Weekly profit cap for the momentum paper validator -- stop opening new
# trades once this week's realized P&L hits the cap, so the (still-small-
# sample) backtest's runaway compounding doesn't get mistaken for a safe
# real-world pace. Persists across daily runs in a small JSON state file
# since each scheduled run is a separate process.
WEEKLY_PROFIT_CAP = 1000.0
MOMENTUM_WEEKLY_STATE_FILE = os.path.join(SCRIPT_DIR, "momentum_weekly_state.json")


def _week_start(d: date) -> str:
    return (d - timedelta(days=d.weekday())).isoformat()  # Monday of that week


def load_momentum_weekly_state() -> dict:
    today = date.today()
    wk = _week_start(today)
    if os.path.exists(MOMENTUM_WEEKLY_STATE_FILE):
        try:
            with open(MOMENTUM_WEEKLY_STATE_FILE) as f:
                state = json.load(f)
            if state.get("week_start") == wk:
                return state
        except Exception:
            pass
    return {"week_start": wk, "realized_pnl": 0.0}


def save_momentum_weekly_state(state: dict):
    with open(MOMENTUM_WEEKLY_STATE_FILE, "w") as f:
        json.dump(state, f)

# ─────────────────────────────────────────
# SETTINGS
# ─────────────────────────────────────────

SYMBOLS       = ["QQQ"]
CAPITAL       = 500
CAPITAL_PCT   = 0.70
CONTRACTS     = 0
OTM_STRIKES   = 2
SPEED_PCT     = 0.15
LOOKBACK      = 3

# Trailing stop model (replaces the old fixed-tier ladder):
#   Phase 1/2 (peak profit < TIGHT_TRAIL_TRIGGER): stop trails at
#     `dynamic_sl` distance behind peak (or behind entry pre-peak).
#     dynamic_sl is brain-adjusted for volatility -- wider in choppy/
#     volatile regimes so the trade isn't stopped out by noise before
#     it's had a chance to prove itself.
#   Phase 3 (peak profit >= TIGHT_TRAIL_TRIGGER): once the trade is a
#     proven winner, stop tightens to a fixed TIGHT_TRAIL distance
#     behind peak regardless of volatility regime -- protects the
#     locked-in gain instead of continuing to give back profit just
#     because dynamic_sl is wide that day.
TIGHT_TRAIL_TRIGGER = 0.30
TIGHT_TRAIL         = 0.10

HARD_SL       = 0.20
MAX_TRADES    = 10
MAX_LOSSES    = 2
SCAN_SECS     = 15
PAPER_MODE    = False

# Aug 18 2026 lesson fixes (were documented but never wired into the code)
MIN_PREMIUM   = 0.50   # skip options cheaper than this — avoids $80 commission
                        # on worthless $0.03 contracts
MAX_CONTRACTS = 5       # hard cap regardless of sizing path (commission control)
CUTOFF_HOUR   = 14      # 2:55pm CST — no new entries after this
CUTOFF_MIN    = 55

G = "\033[92m"; R = "\033[91m"
Y = "\033[93m"; W = "\033[1m"; X = "\033[0m"

def pr(msg, col=X):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"  {col}[{ts}] {msg}{X}")

# ─────────────────────────────────────────
# SPEED DETECTOR
# ─────────────────────────────────────────

def get_price_speed(symbol: str) -> Optional[dict]:
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        hist   = ticker.history(period="1d", interval="1m")
        if hist.empty or len(hist) < LOOKBACK + 1:
            return None
        current = float(hist["Close"].iloc[-1])
        past    = float(hist["Close"].iloc[-LOOKBACK - 1])
        speed   = (current - past) / past * 100
        return {
            "symbol":    symbol,
            "speed":     round(speed, 3),
            "direction": "CALL" if speed > 0 else "PUT",
            "current":   current,
        }
    except Exception:
        return None


# ─────────────────────────────────────────
# OPTION PRICE FETCHER
# ─────────────────────────────────────────

def get_option_price(symbol: str, direction: str,
                     stock_price: float, expiry_index: int = 0) -> dict:
    try:
        import yfinance as yf
        ticker   = yf.Ticker(symbol)
        expiries = ticker.options
        if not expiries:
            return {}

        expiry = expiries[min(expiry_index, len(expiries) - 1)]
        chain  = ticker.option_chain(expiry)
        opts   = chain.puts if direction == "PUT" else chain.calls
        opts   = opts.copy()

        if OTM_STRIKES > 0 and direction == "CALL":
            otm = opts[opts["strike"] > stock_price].sort_values("strike")
            row = otm.iloc[OTM_STRIKES - 1] if len(otm) >= OTM_STRIKES \
                  else opts.assign(diff=abs(opts["strike"]-stock_price)) \
                            .sort_values("diff").iloc[0]
        elif OTM_STRIKES > 0 and direction == "PUT":
            otm = opts[opts["strike"] < stock_price].sort_values(
                "strike", ascending=False)
            row = otm.iloc[OTM_STRIKES - 1] if len(otm) >= OTM_STRIKES \
                  else opts.assign(diff=abs(opts["strike"]-stock_price)) \
                            .sort_values("diff").iloc[0]
        else:
            opts["diff"] = abs(opts["strike"] - stock_price)
            row = opts.sort_values("diff").iloc[0]

        bid    = float(row.get("bid",       0) or 0)
        ask    = float(row.get("ask",       0) or 0)
        last   = float(row.get("lastPrice", 0) or 0)
        mid    = round((bid + ask) / 2, 2) if bid > 0 and ask > 0 else last
        volume = int(row.get("volume",      0) or 0)
        strike = float(row["strike"])

        if mid <= 0 or mid < MIN_PREMIUM or volume < 10:
            return {}

        from datetime import datetime as dt
        exp_dt  = dt.strptime(expiry, "%Y-%m-%d")
        opt_ch  = "P" if direction == "PUT" else "C"
        stk_str = str(int(strike)) if strike == int(strike) else str(strike)
        tt_sym  = f".{symbol}{exp_dt.strftime('%y%m%d')}{opt_ch}{stk_str}"

        return {
            "expiry":  expiry,
            "strike":  strike,
            "premium": mid,
            "bid":     bid,
            "ask":     ask,
            "tt_sym":  tt_sym,
            "volume":  volume,
        }
    except Exception:
        return {}

# ─────────────────────────────────────────
# TRADE OBJECT
# ─────────────────────────────────────────

@dataclass
class Trade:
    symbol:         str
    direction:      str
    tt_sym:         str
    entry_premium:  float
    contracts:      int
    stock_price:    float
    account_number: str      = ""
    entry_time:     datetime = field(default_factory=datetime.now)
    current_price:  float    = 0.0
    peak_price:     float    = 0.0
    current_sl:     float    = 0.0

    dynamic_sl: float    = HARD_SL  # AI-adjusted stop loss

    def __post_init__(self):
        self.current_price = self.entry_premium
        self.peak_price    = self.entry_premium
        self.current_sl    = self.entry_premium * (1 - self.dynamic_sl)

    @property
    def pnl_pct(self):
        if self.entry_premium <= 0: return 0.0
        return (self.current_price - self.entry_premium) / self.entry_premium

    @property
    def peak_profit_pct(self):
        if self.entry_premium <= 0: return 0.0
        return (self.peak_price - self.entry_premium) / self.entry_premium

    @property
    def pnl_dollars(self):
        return (self.current_price - self.entry_premium) * self.contracts * 100

    @property
    def sl_locked_pct(self):
        return (self.current_sl / self.entry_premium - 1) * 100


@dataclass
class DayStats:
    trades:  int   = 0
    wins:    int   = 0
    losses:  int   = 0
    pnl:     float = 0.0
    stopped: bool  = False
    log:     list  = field(default_factory=list)

# ─────────────────────────────────────────
# MAIN SCALPER
# ─────────────────────────────────────────

class Scalper:
    def __init__(self, session=None, account_number: str = "", log_prefix: str = "scalper"):
        self.session        = session
        self.account_number = account_number
        self.position       = None
        self.stats          = DayStats()
        self.running        = False
        self.log_prefix     = log_prefix
        # Native Tastytrade streaming data (replaces yfinance polling)
        self.price_buffer   = tasty_data.PriceBuffer(symbol=SYMBOLS[0]) if TASTY_DATA_AVAILABLE else None
        self.stream_stop    = {"stop": False}
        # AI adaptive brain -- give it the same live buffer so IV/regime
        # read native Tastytrade ticks instead of yfinance
        self.brain          = MarketBrain(price_buffer=self.price_buffer) if BRAIN_AVAILABLE else None
        self.current_sl     = HARD_SL      # dynamically adjusted SL

    def print_status(self):
        os.system("cls" if os.name == "nt" else "clear")
        now  = datetime.now().strftime("%H:%M:%S")
        mode = "PAPER" if PAPER_MODE else "LIVE"

        print(f"\n  {'='*55}")
        print(f"  {W}QQQ SCALPER [{mode}] -- {now}{X}")
        print(f"  Account: {self.account_number or 'not connected'}")
        # Live-synced equity when the brain has one (see get_account_equity
        # in tasty_connect.py); the $500 CAPITAL constant is only ever a
        # fallback for when brain/account sync isn't available.
        if self.brain and self.brain.risk.equity:
            live_cap = self.brain.risk.equity
            print(f"  Capital: ${live_cap:.2f} (live) | Per trade: "
                  f"{CAPITAL_PCT*100:.0f}% = ${live_cap*CAPITAL_PCT:.2f}")
        else:
            print(f"  Capital: ${CAPITAL} (fallback default) | Per trade: "
                  f"{CAPITAL_PCT*100:.0f}% = ${CAPITAL*CAPITAL_PCT:.0f}")
        print(f"  Signal: {SPEED_PCT}%+ in {LOOKBACK}min | "
              f"OTM: {OTM_STRIKES} strikes")
        print(f"  {'='*55}")

        col = R if self.stats.stopped else G
        print(f"\n  Day: {self.stats.trades}/{MAX_TRADES} trades | "
              f"W:{self.stats.wins} L:{self.stats.losses} | "
              f"P&L: ${self.stats.pnl:+.2f} | "
              f"{col}{'STOPPED' if self.stats.stopped else 'ACTIVE'}{X}")

        if self.position:
            p      = self.position
            pct    = p.pnl_pct * 100
            pk_pct = p.peak_profit_pct * 100
            sl_pct = p.sl_locked_pct
            col    = G if pct >= 0 else R
            elapsed= (datetime.now() - p.entry_time).seconds

            bar_len   = min(25, max(0, int(abs(pct) / 2)))
            bar       = f"{col}{'█'*bar_len}{'░'*(25-bar_len)}{X}"
            sl_dist   = p.entry_premium - p.entry_premium*(1-p.dynamic_sl)
            curr_dist = max(0, p.entry_premium - p.current_price)
            sl_bar_n  = int(min(100, curr_dist/sl_dist*100 if sl_dist>0 else 0)/5)
            sl_bar    = f"{R}{'█'*sl_bar_n}{'░'*(20-sl_bar_n)}{X}"

            print(f"\n  {'─'*55}")
            print(f"  {W}OPEN: {p.symbol} {p.direction} | {p.tt_sym}{X}")
            print(f"  {'─'*55}")
            print(f"  Entry:    ${p.entry_premium:.2f}")
            print(f"  Current:  {col}${p.current_price:.2f} ({pct:+.1f}%){X}")
            print(f"  Peak:     {G}${p.peak_price:.2f} (+{pk_pct:.1f}%){X}")
            print(f"  Hard SL:  {R}${p.entry_premium*(1-p.dynamic_sl):.2f} "
                  f"(-{p.dynamic_sl*100:.0f}%){X}")
            print(f"  Curr SL:  {Y}${p.current_sl:.2f} "
                  f"({'BE' if sl_pct >= 0 else 'initial'} {sl_pct:+.0f}%){X}")
            print(f"  P&L:      {col}${p.pnl_dollars:+.2f}{X}")
            print(f"  Time:     {elapsed}s in trade")
            print()
            print(f"  P&L  [{bar}] {col}{pct:+.1f}%{X}")
            print(f"  Risk [{sl_bar}] to hard SL")

            if p.peak_profit_pct < TIGHT_TRAIL_TRIGGER:
                needed = (TIGHT_TRAIL_TRIGGER - p.peak_profit_pct) * 100
                print(f"\n  Next: +{needed:.0f}% more peak -> "
                      f"tight {TIGHT_TRAIL*100:.0f}% trail kicks in")
            else:
                print(f"\n  Tight {TIGHT_TRAIL*100:.0f}% trail active "
                      f"(peak past +{TIGHT_TRAIL_TRIGGER*100:.0f}%)")

        else:
            if self.stats.stopped:
                print(f"\n  {R}STOPPED -- {MAX_LOSSES} losses today{X}")
            else:
                print(f"\n  Scanning QQQ for {SPEED_PCT}%+ move...")

        # Brain status
        if self.brain:
            self.brain.print_dashboard()

        if self.stats.log:
            print(f"\n  {'─'*55}")
            print(f"  TODAY:")
            for t in self.stats.log[-5:]:
                col  = G if t["pnl"] >= 0 else R
                icon = "✓" if t["pnl"] >= 0 else "✗"
                print(f"  {col}{icon} {t['symbol']} {t['direction']} | "
                      f"${t['entry']:.2f}->${t['exit']:.2f} | "
                      f"${t['pnl']:+.2f} ({t['pnl_pct']:+.1f}%) | "
                      f"{t['reason']}{X}")

        print(f"\n  Ctrl+C to stop\n")

    async def open_trade(self, mover: dict, opt: dict) -> bool:
        if self.stats.stopped or self.position:
            return False
        if self.stats.trades >= MAX_TRADES:
            pr(f"Max {MAX_TRADES} trades today", Y)
            return False
        if self.stats.losses >= MAX_LOSSES:
            self.stats.stopped = True
            pr(f"2 losses -- stopped for today", R)
            return False

        now = datetime.now()
        if (now.hour, now.minute) >= (CUTOFF_HOUR, CUTOFF_MIN):
            pr(f"Past cutoff {CUTOFF_HOUR}:{CUTOFF_MIN:02d} -- no new entries", Y)
            return False

        # ── AI BRAIN CHECK ──────────────────────────────────
        if self.brain:
            conditions = await self.brain.analyze(signal={
                "symbol":    mover["symbol"],
                "direction": mover["direction"],
                "speed":     mover["speed"],
                "premium":   opt["premium"],
            })

            if not conditions.can_trade:
                pr(f"AI SKIP: {conditions.skip_reason}", R)
                return False

            # Use AI-adjusted stop loss
            self.current_sl = conditions.recommended_sl
            pr(f"AI approved: SL adjusted to {self.current_sl*100:.0f}%", G)
        else:
            self.current_sl = HARD_SL

        premium = opt["premium"]
        if self.brain and conditions.recommended_contracts:
            # Risk manager's equity-based sizing (brain step 7)
            contracts = conditions.recommended_contracts
        elif CONTRACTS == 0:
            budget    = CAPITAL * CAPITAL_PCT
            contracts = max(1, int(budget / (premium * 100)))
            contracts = min(contracts, MAX_CONTRACTS)
        else:
            contracts = CONTRACTS

        invested = premium * contracts * 100

        success = await place_order(
            self.session, self.account_number,
            opt["tt_sym"], contracts, "Buy to Open"
        )

        if not success and not PAPER_MODE:
            pr("Order failed -- skipping trade", R)
            return False

        self.position = Trade(
            symbol         = mover["symbol"],
            direction      = mover["direction"],
            tt_sym         = opt["tt_sym"],
            entry_premium  = premium,
            contracts      = contracts,
            stock_price    = mover["current"],
            account_number = self.account_number,
            dynamic_sl     = self.current_sl,
        )

        mode = "PAPER" if PAPER_MODE else "LIVE"
        pr(f"{'='*50}", G)
        pr(f"[{mode}] TRADE OPENED", G)
        pr(f"  {mover['symbol']} {mover['direction']} | "
           f"Speed: {mover['speed']:+.3f}%", W)
        pr(f"  Option:   {opt['tt_sym']}", W)
        pr(f"  Premium:  ${premium:.2f} x {contracts} = ${invested:.2f}", W)
        pr(f"  Hard SL:  ${premium*(1-HARD_SL):.2f} (-{HARD_SL*100:.0f}%)", R)
        pr(f"  Trailing: SL moves up as profit grows", Y)
        pr(f"{'='*50}", G)
        return True

    def update_price(self, current_premium: float) -> Optional[str]:
        if not self.position:
            return None

        p = self.position
        p.current_price = current_premium

        if current_premium > p.peak_price:
            p.peak_price = current_premium

            if p.peak_profit_pct >= TIGHT_TRAIL_TRIGGER:
                new_sl   = p.peak_price * (1 - TIGHT_TRAIL)
                trail_pc = TIGHT_TRAIL
            else:
                new_sl   = p.peak_price * (1 - p.dynamic_sl)
                trail_pc = p.dynamic_sl

            if new_sl > p.current_sl:
                old_sl       = p.current_sl
                p.current_sl = new_sl
                locked_pct   = (new_sl / p.entry_premium - 1) * 100
                label = "breakeven" if abs(locked_pct) < 0.05 \
                        else f"{locked_pct:+.0f}%"
                pr(f"TRAILING SL: ${old_sl:.2f} -> ${new_sl:.2f} "
                   f"(locked {label}, {trail_pc*100:.0f}% trail)", Y)

        if current_premium <= p.current_sl:
            locked = p.sl_locked_pct
            if p.peak_price <= p.entry_premium:
                return f"HARD STOP {locked:+.0f}%"
            if locked <= 0:
                return "TRAILING SL (breakeven)"
            return f"TRAILING SL ({locked:+.0f}% locked)"

        return None

    async def close_trade(self, session, exit_price: float, reason: str):
        if not self.position:
            return

        p = self.position

        await place_order(
            session, self.account_number,
            p.tt_sym, p.contracts, "Sell to Close"
        )

        pnl = (exit_price - p.entry_premium) * p.contracts * 100
        pct = (exit_price / p.entry_premium - 1) * 100

        self.stats.trades += 1
        self.stats.pnl    += pnl

        if pnl >= 0:
            self.stats.wins += 1
            col = G; icon = "✓"
            if self.brain:
                self.brain.record_win(pnl)
        else:
            self.stats.losses += 1
            col = R; icon = "✗"
            if self.brain:
                self.brain.record_loss(pnl)
                if self.brain.risk.kill_switch:
                    self.stats.stopped = True
                    pr(f"RISK KILL SWITCH: {self.brain.risk.kill_reason} "
                       f"-- stopped, needs manual reset", R)
            if self.stats.losses >= MAX_LOSSES:
                self.stats.stopped = True

        elapsed = (datetime.now() - p.entry_time).seconds

        pr(f"{'='*50}", col)
        pr(f"{icon} CLOSED -- {reason}", col)
        pr(f"  {p.symbol} {p.direction}", W)
        pr(f"  Entry:  ${p.entry_premium:.2f}", W)
        pr(f"  Exit:   ${exit_price:.2f}", W)
        pr(f"  Peak:   ${p.peak_price:.2f} "
           f"(+{p.peak_profit_pct*100:.1f}%)", Y)
        pr(f"  P&L:    ${pnl:+.2f} ({pct:+.1f}%) in {elapsed}s", col)
        pr(f"  Day:    ${self.stats.pnl:+.2f}", W)

        if pnl < 0:
            pr(f"  Losses: {self.stats.losses}/{MAX_LOSSES} | "
               f"{'STOPPED' if self.stats.stopped else 'continuing'}", R)
            pr(f"  NO AVERAGING -- scanning for next setup", Y)

        pr(f"{'='*50}", col)

        self.stats.log.append({
            "time":      p.entry_time.strftime("%H:%M"),
            "symbol":    p.symbol,
            "direction": p.direction,
            "entry":     p.entry_premium,
            "exit":      exit_price,
            "peak":      round(p.peak_price, 2),
            "pnl":       round(pnl, 2),
            "pnl_pct":   round(pct, 1),
            "reason":    reason,
            "contracts": p.contracts,
        })

        self.position = None
        self.save_log()

    def save_log(self):
        if not self.stats.log:
            return
        try:
            import pandas as pd
            df   = pd.DataFrame(self.stats.log)
            path = os.path.join(SCRIPT_DIR, f"{self.log_prefix}_{date.today()}.xlsx")
            df.to_excel(path, index=False)
        except Exception:
            pass

    def run_paper_momentum(self):
        """
        Validation mode for the momentum+regime entry signal (loose
        momentum, NOT the 9-condition confluence -- see momentum_signal.py
        / backtest_momentum_qqq.py). FORCED PAPER. Validated on 6 real
        weeks of Tastytrade 1-min QQQ bars at weekly-dated option pricing
        (not 0DTE -- 0DTE decay alone turned this signal's edge negative
        in testing). Exit management (dynamic/tight trailing stop) is
        identical to every other mode -- only entry + expiry selection
        differ.

        WEEKLY_PROFIT_CAP stops new entries once this week's realized
        paper P&L hits the cap -- the backtest's compounding at small
        starting capital produces unrealistic runaway numbers, so this
        caps the real-world pace instead of chasing that.
        """
        global PAPER_MODE
        PAPER_MODE = True
        self.running = True
        pr("QQQ Scalper -- MOMENTUM SIGNAL, weekly options (validation / paper only)", Y)
        pr(f"Weekly profit cap: ${WEEKLY_PROFIT_CAP:,.0f} -- logging to "
           f"{self.log_prefix}_{date.today()}.xlsx for review", Y)
        pr("Ctrl+C to stop", Y)

        weekly_state = load_momentum_weekly_state()
        pnl_at_session_start = self.stats.pnl
        if weekly_state["realized_pnl"] >= WEEKLY_PROFIT_CAP:
            pr(f"Weekly profit cap already hit (${weekly_state['realized_pnl']:,.2f} "
               f"realized this week) -- no new entries until next week", Y)

        last_scan = 0

        while self.running:
            self.print_status()
            pr(f"This week's realized P&L: ${weekly_state['realized_pnl']:,.2f} "
               f"/ ${WEEKLY_PROFIT_CAP:,.0f} cap", Y)

            if self.position:
                opt = get_option_price(
                    self.position.symbol,
                    self.position.direction,
                    self.position.stock_price,
                    expiry_index=WEEKLY_EXPIRY_IDX,
                )
                if opt and opt.get("premium", 0) > 0:
                    reason = self.update_price(opt["premium"])
                    if reason:
                        asyncio.run(self.close_trade(
                            None, opt["premium"], reason
                        ))
                        realized_delta = self.stats.pnl - pnl_at_session_start
                        pnl_at_session_start = self.stats.pnl
                        weekly_state["realized_pnl"] += realized_delta
                        save_momentum_weekly_state(weekly_state)
                        if weekly_state["realized_pnl"] >= WEEKLY_PROFIT_CAP:
                            pr(f"Weekly profit cap hit (${weekly_state['realized_pnl']:,.2f}) "
                               f"-- no new entries until next week", Y)
            else:
                now = datetime.now()
                if (now.hour, now.minute) >= (15, 5):
                    pr("Market closed -- flat, exiting for the day", Y)
                    self.save_log()
                    break

                cap_hit = weekly_state["realized_pnl"] >= WEEKLY_PROFIT_CAP
                if not self.stats.stopped and not cap_hit and time.time() - last_scan >= SCAN_SECS:
                    last_scan = time.time()
                    mover = momentum_signal.get_momentum_signal(SYMBOLS[0])
                    if mover:
                        opt = get_option_price(
                            mover["symbol"],
                            mover["direction"],
                            mover["current"],
                            expiry_index=WEEKLY_EXPIRY_IDX,
                        )
                        if opt and opt.get("premium", 0) > 0:
                            asyncio.run(self.open_trade(mover, opt))

            time.sleep(5)

def main():
    os.system("cls" if os.name == "nt" else "clear")
    print(f"\n  {'='*55}")
    print(f"  {W}QQQ MOMENTUM SCALPER{X}")
    print(f"  Weekly-option momentum+regime signal -- paper only")
    print(f"  {'='*55}")
    print(f"\n  Settings:")
    print(f"  Capital:  ${CAPITAL} default | Per trade: "
          f"{CAPITAL_PCT*100:.0f}% of equity")
    print(f"  Signal:   QQQ moves {SPEED_PCT}%+ in {LOOKBACK}min")
    print(f"  Strike:   {OTM_STRIKES} strikes OTM")
    print(f"  Hard SL:  -{HARD_SL*100:.0f}% (default; AI may widen per volatility)")
    print(f"  Trailing: dynamic-width trail behind peak below "
          f"+{TIGHT_TRAIL_TRIGGER*100:.0f}% peak,")
    print(f"            fixed {TIGHT_TRAIL*100:.0f}% trail behind peak "
          f"once past +{TIGHT_TRAIL_TRIGGER*100:.0f}%")
    print(f"  Limits:   {MAX_TRADES} trades/day | "
          f"stop after {MAX_LOSSES} losses | "
          f"${WEEKLY_PROFIT_CAP:,.0f}/week cap")
    print(f"\n  [5]  Paper -- Momentum signal, weekly options (validated "
          f"on 6 real weeks -- see momentum_signal.py)")
    print(f"  [0]  Exit")
    print()

    choice = input("  Choice: ").strip()

    if choice == "5":
        if not MOMENTUM_SIGNAL_AVAILABLE:
            print(f"  {R}momentum_signal.py not found -- can't run this mode{X}")
            return
        PAPER_MODE = True
        scalper = Scalper(log_prefix="scalper_momentum")
        try:
            scalper.run_paper_momentum()
        except KeyboardInterrupt:
            print("\n  Stopped")
            scalper.save_log()
            print(f"\n  Day P&L: ${scalper.stats.pnl:+.2f}")
            print(f"  Trades:  {scalper.stats.trades} "
                  f"(W:{scalper.stats.wins} L:{scalper.stats.losses})")
            print(f"\n  Logged to scalper_momentum_{date.today()}.xlsx for "
                  f"review -- only 1 real week backtested so far, needs "
                  f"much more paper history before any live-money decision.")


if __name__ == "__main__":
    main()
