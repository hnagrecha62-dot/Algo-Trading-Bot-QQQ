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

# Native Tastytrade market data (replaces yfinance for live/paper-real-prices modes)
try:
    import tasty_data
    TASTY_DATA_AVAILABLE = True
except ImportError:
    TASTY_DATA_AVAILABLE = False
    print("tasty_data.py not found — live/paper-real modes need it; "
          "falling back to yfinance where possible")

# Combined v2 signal (2026-12-30 quant review) -- UT Bot + EMA + speed +
# regime quality + volume confirmation. Backtested as the most selective,
# best risk-profile entry so far, but only fired ~2x in 8 backtested
# days -- NOT statistically validated (n=2). Mode [4] below runs this
# forced-paper so it can accumulate a real sample before ever being
# considered for live money.
try:
    import combined_signal
    COMBINED_SIGNAL_AVAILABLE = True
except ImportError:
    COMBINED_SIGNAL_AVAILABLE = False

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


def find_fastest_mover() -> Optional[dict]:
    results = []
    for sym in SYMBOLS:
        data = get_price_speed(sym)
        if data and abs(data["speed"]) >= SPEED_PCT:
            results.append(data)
    if not results:
        return None
    results.sort(key=lambda x: abs(x["speed"]), reverse=True)
    best = results[0]
    pr(f"SIGNAL: {best['symbol']} {best['speed']:+.3f}% "
       f"in {LOOKBACK}min -> {best['direction']}", G)
    return best


def find_fastest_mover_live(buffer) -> Optional[dict]:
    """
    Native-Tastytrade replacement for find_fastest_mover(): reads off
    the continuously-streamed PriceBuffer (tasty_data.py) instead of
    polling yfinance. Instant -- no network call on this path at all,
    since the buffer is kept warm by a background streaming task.
    """
    data = buffer.speed_pct(LOOKBACK)
    if not data or abs(data["speed"]) < SPEED_PCT:
        return None
    pr(f"SIGNAL: {data['symbol']} {data['speed']:+.3f}% "
       f"in {LOOKBACK}min -> {data['direction']}", G)
    return data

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
# ORDER PLACEMENT — uses OCC symbol format
# ─────────────────────────────────────────

async def place_order(session, account_number: str,
                      tt_sym: str, contracts: int,
                      action: str) -> bool:
    """
    Place order on Tastytrade.
    Converts streamer symbol (.QQQ260818C718)
    to OCC format (QQQ   260818C00718000) for orders.
    """
    if PAPER_MODE or session is None:
        pr(f"[PAPER] {action} {contracts}x {tt_sym}", Y)
        return True

    try:
        from tastytrade import Account
        from tastytrade.instruments import Option
        from tastytrade.order import (
            NewOrder, OrderAction, OrderTimeInForce,
            OrderType, InstrumentType, Leg
        )

        # Convert streamer symbol to OCC format
        # .QQQ260818C718 -> QQQ   260818C00718000
        occ_sym = Option.streamer_symbol_to_occ(tt_sym)
        if not occ_sym:
            pr(f"Cannot convert symbol {tt_sym} to OCC", R)
            return False

        pr(f"Symbol: {tt_sym} -> OCC: {occ_sym}", Y)

        action_map = {
            "Buy to Open":   OrderAction.BUY_TO_OPEN,
            "Sell to Close": OrderAction.SELL_TO_CLOSE,
        }

        account = await Account.get(session, account_number)
        order   = NewOrder(
            time_in_force = OrderTimeInForce.DAY,
            order_type    = OrderType.MARKET,
            legs          = [Leg(
                instrument_type = InstrumentType.EQUITY_OPTION,
                symbol          = occ_sym,
                action          = action_map[action],
                quantity        = contracts,
            )]
        )

        result = await account.place_order(session, order, dry_run=False)
        pr(f"ORDER PLACED: {action} {contracts}x {occ_sym}", G)
        return True

    except Exception as e:
        pr(f"Order failed: {e}", R)
        time.sleep(3)
        return False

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

    async def run_live(self, session):
        """
        Continuous WebSocket streaming.
        SL checked on every price tick.
        Real orders placed via Tastytrade API.
        """
        from tastytrade import DXLinkStreamer
        from tastytrade.dxfeed import Quote

        self.running = True
        mode = "PAPER (real prices)" if PAPER_MODE else "LIVE TRADING"
        pr(f"QQQ Scalper started -- {mode}", G)
        pr(f"Account: {self.account_number}", Y)
        pr(f"Signal: {SPEED_PCT}%+ in {LOOKBACK}min | "
           f"SL checked every tick", G)

        # Native Tastytrade streaming feed for the underlying -- replaces
        # the old 15s yfinance poll. Runs continuously in the background;
        # find_fastest_mover_live() reads the warm buffer instantly.
        stream_task = None
        if TASTY_DATA_AVAILABLE and self.price_buffer is not None:
            stream_task = asyncio.create_task(
                tasty_data.stream_underlying(
                    session, SYMBOLS[0], self.price_buffer, self.stream_stop
                )
            )
            pr(f"Native Tastytrade data feed active for {SYMBOLS[0]} "
               f"(no Yahoo Finance in this path)", G)
        else:
            pr("tasty_data unavailable -- entry scan falling back to "
               "yfinance polling every SCAN_SECS", Y)

        last_scan    = 0
        last_display = 0

        try:
            await self._run_live_loop(session, last_scan, last_display)
        finally:
            self.stream_stop["stop"] = True
            if stream_task:
                stream_task.cancel()

    async def _run_live_loop(self, session, last_scan, last_display):
        from tastytrade import DXLinkStreamer
        from tastytrade.dxfeed import Quote

        last_equity_sync = time.time()  # already synced once at startup

        while self.running:

            if time.time() - last_display >= 3:
                self.print_status()
                last_display = time.time()

            # Periodic resync to the real Tastytrade balance -- catches
            # anything our local win/loss deltas wouldn't (fees, prior
            # session drift, manual account activity). Only when flat
            # (no open position) so it never fires mid-trade. Read-only.
            if (not self.position and self.brain and self.account_number
                    and time.time() - last_equity_sync >= 600):
                last_equity_sync = time.time()
                try:
                    from tasty_connect import get_account_equity
                    live_equity = await get_account_equity(session, self.account_number)
                    if live_equity > 0:
                        self.brain.risk.equity = live_equity
                        self.brain.risk.peak_equity = max(
                            self.brain.risk.peak_equity, live_equity
                        )
                        from market_brain import save_risk_state
                        save_risk_state(self.brain.risk)
                except Exception as e:
                    pr(f"Equity resync failed: {e}", Y)

            if self.position:
                try:
                    async with DXLinkStreamer(session) as streamer:
                        await streamer.subscribe(
                            Quote, [self.position.tt_sym]
                        )

                        async for quote in streamer.listen(Quote):
                            bid = float(getattr(quote, 'bid_price', 0) or 0)
                            ask = float(getattr(quote, 'ask_price', 0) or 0)

                            if bid > 0 and ask > 0:
                                mid    = round((bid + ask) / 2, 3)
                                reason = self.update_price(mid)

                                if time.time() - last_display >= 3:
                                    self.print_status()
                                    last_display = time.time()

                                if reason:
                                    await self.close_trade(
                                        session, mid, reason
                                    )
                                    break

                            if not self.position:
                                break

                except Exception as e:
                    pr(f"Stream error: {e} -- retrying", Y)
                    await asyncio.sleep(2)

            elif not self.stats.stopped:
                if time.time() - last_scan >= SCAN_SECS:
                    last_scan = time.time()
                    mover = None

                    if TASTY_DATA_AVAILABLE and self.price_buffer is not None:
                        # UT Bot gate: only inside the configured morning
                        # window, and only when the (unchanged) regime
                        # detector already agrees the market is trending.
                        # Native buffer read, no network call either way.
                        now_t = datetime.now()
                        in_window = UT_BOT_START <= (now_t.hour, now_t.minute) < UT_BOT_END
                        if UT_BOT_ENABLED and BRAIN_AVAILABLE and in_window:
                            regime_data = market_brain.detect_regime(self.price_buffer)
                            trending = (
                                regime_data.get("regime") in ("TRENDING", "WEAK_TREND")
                                and regime_data.get("trend_strength", 0) >= UT_BOT_MIN_TREND_STRENGTH
                            )
                            if trending:
                                ut_sig = market_brain.ut_bot_signal(self.price_buffer)
                                if ut_sig:
                                    mover = {
                                        "symbol": SYMBOLS[0],
                                        "speed": regime_data.get("trend_strength", 0),
                                        "direction": ut_sig["direction"],
                                        "current": ut_sig["current"],
                                    }
                                    pr(f"UT Bot crossover: {ut_sig['direction']} "
                                       f"(regime {regime_data['regime']}, "
                                       f"trend {regime_data['trend_strength']:.2f})", G)

                        if mover is None:
                            mover = find_fastest_mover_live(self.price_buffer)
                    else:
                        mover = find_fastest_mover()

                    if mover:
                        if TASTY_DATA_AVAILABLE:
                            opt = await tasty_data.get_atm_option(
                                session, mover["symbol"],
                                mover["direction"], mover["current"]
                            )
                        else:
                            opt = get_option_price(
                                mover["symbol"],
                                mover["direction"],
                                mover["current"]
                            )
                        if opt and opt.get("premium", 0) < MIN_PREMIUM:
                            pr(f"Premium ${opt.get('premium', 0):.2f} below "
                               f"${MIN_PREMIUM:.2f} floor -- skipping", Y)
                            opt = {}
                        if opt and opt.get("premium", 0) > 0:
                            vol_str = f"vol:{opt['volume']}" if opt.get("volume", -1) >= 0 else "vol:n/a (native feed)"
                            pr(f"Option: {opt['tt_sym']} "
                               f"${opt['premium']:.2f} {vol_str}", G)
                            await self.open_trade(mover, opt)
                        else:
                            pr("No liquid option -- waiting", Y)

            await asyncio.sleep(0.5)

    def run_paper_yfinance(self):
        global PAPER_MODE
        PAPER_MODE   = True
        self.running = True
        pr("QQQ Scalper -- PAPER MODE yfinance", Y)
        pr("Ctrl+C to stop", Y)

        last_scan = 0

        while self.running:
            self.print_status()

            if self.position:
                opt = get_option_price(
                    self.position.symbol,
                    self.position.direction,
                    self.position.stock_price
                )
                if opt and opt.get("premium", 0) > 0:
                    reason = self.update_price(opt["premium"])
                    if reason:
                        asyncio.run(self.close_trade(
                            None, opt["premium"], reason
                        ))
            elif not self.stats.stopped:
                if time.time() - last_scan >= SCAN_SECS:
                    last_scan = time.time()
                    mover = find_fastest_mover()
                    if mover:
                        opt = get_option_price(
                            mover["symbol"],
                            mover["direction"],
                            mover["current"]
                        )
                        if opt and opt.get("premium", 0) > 0:
                            asyncio.run(self.open_trade(mover, opt))

            time.sleep(5)

    def run_paper_combined_v2(self):
        """
        Validation mode for the 2026-12-30 combined entry signal (UT Bot +
        EMA + speed + regime + volume confirmation -- see combined_signal.py).
        FORCED PAPER, no exceptions -- this signal backtested with n=2 over
        8 days, which is not a real sample. This mode exists purely to
        accumulate real occurrences over time before any live-money
        decision is made. Exit management (dynamic/tight trailing stop)
        is identical to every other mode -- only the entry differs.
        """
        global PAPER_MODE
        PAPER_MODE = True
        self.running = True
        pr("QQQ Scalper -- COMBINED V2 SIGNAL (validation / paper only)", Y)
        pr("This entry signal is NOT yet validated -- logging to "
           f"{self.log_prefix}_{date.today()}.xlsx for review", Y)
        pr("Ctrl+C to stop", Y)

        last_scan = 0

        while self.running:
            self.print_status()

            if self.position:
                opt = get_option_price(
                    self.position.symbol,
                    self.position.direction,
                    self.position.stock_price
                )
                if opt and opt.get("premium", 0) > 0:
                    reason = self.update_price(opt["premium"])
                    if reason:
                        asyncio.run(self.close_trade(
                            None, opt["premium"], reason
                        ))
            else:
                # Self-exit once the market's closed (15:00 CST / 16:00 ET)
                # and flat -- lets an unattended scheduled run end cleanly
                # on its own every day instead of needing an external kill.
                now = datetime.now()
                if (now.hour, now.minute) >= (15, 5):
                    pr("Market closed -- flat, exiting for the day", Y)
                    self.save_log()
                    break

                if not self.stats.stopped and time.time() - last_scan >= SCAN_SECS:
                    last_scan = time.time()
                    mover = combined_signal.get_combined_signal(SYMBOLS[0])
                    if mover:
                        opt = get_option_price(
                            mover["symbol"],
                            mover["direction"],
                            mover["current"]
                        )
                        if opt and opt.get("premium", 0) > 0:
                            asyncio.run(self.open_trade(mover, opt))

            time.sleep(5)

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

# ─────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────

async def main_async(paper_mode: bool = False):
    global PAPER_MODE
    PAPER_MODE = paper_mode

    from tasty_connect import load_config, load_token
    from tastytrade import Session, Account

    print("\n  Connecting to Tastytrade...")
    config = load_config()
    token  = load_token(is_paper=paper_mode)

    if not config or not token:
        print(f"  {R}No token found -- run tasty_connect.py first{X}")
        return

    try:
        session = Session(
            provider_secret = config["client_secret"],
            refresh_token   = token,
            is_test         = False,
        )
        print(f"  {G}Connected!{X}")

        async with session:
            account_number = ""
            try:
                accounts = await Account.get(session)
                acc      = accounts[0] if isinstance(accounts, list) \
                           else accounts
                account_number = acc.account_number
                mode = "PAPER" if paper_mode else "LIVE"
                print(f"  Account: {account_number} [{mode}]")
            except Exception as e:
                print(f"  Account lookup failed: {e}")
                print(f"  Continuing without account number...")

            scalper = Scalper(
                session        = session,
                account_number = account_number,
            )

            # Sync risk-manager equity to the REAL account balance before
            # trading starts, instead of trusting the hardcoded $500
            # STARTING_CAPITAL / CAPITAL constants. Read-only call
            # (get_balances) -- cannot move money.
            if scalper.brain and account_number:
                from tasty_connect import get_account_equity
                live_equity = await get_account_equity(session, account_number)
                if live_equity > 0:
                    old = scalper.brain.risk.equity
                    scalper.brain.risk.equity = live_equity
                    scalper.brain.risk.peak_equity = max(
                        scalper.brain.risk.peak_equity, live_equity
                    )
                    from market_brain import save_risk_state
                    save_risk_state(scalper.brain.risk)
                    print(f"  {G}Equity synced to live balance: "
                          f"${old:.2f} -> ${live_equity:.2f}{X}")
                else:
                    print(f"  {Y}Could not read live balance -- "
                          f"using last known equity ${scalper.brain.risk.equity:.2f} "
                          f"(from brain_state.json / STARTING_CAPITAL default){X}")

            await scalper.run_live(session)

    except Exception as e:
        print(f"  {R}Connection failed: {e}{X}")


def main():
    os.system("cls" if os.name == "nt" else "clear")
    print(f"\n  {'='*55}")
    print(f"  {W}QQQ MOMENTUM SCALPER{X}")
    print(f"  Real orders + continuous streaming + trailing SL")
    print(f"  {'='*55}")
    print(f"\n  Settings:")
    print(f"  Capital:  ${CAPITAL} default (synced to live Tastytrade "
          f"balance once connected) | Per trade: "
          f"{CAPITAL_PCT*100:.0f}% of equity")
    print(f"  Signal:   QQQ moves {SPEED_PCT}%+ in {LOOKBACK}min")
    print(f"  Strike:   {OTM_STRIKES} strikes OTM")
    print(f"  Hard SL:  -{HARD_SL*100:.0f}% (default; AI may widen per volatility)")
    print(f"  Trailing: dynamic-width trail behind peak below "
          f"+{TIGHT_TRAIL_TRIGGER*100:.0f}% peak,")
    print(f"            fixed {TIGHT_TRAIL*100:.0f}% trail behind peak "
          f"once past +{TIGHT_TRAIL_TRIGGER*100:.0f}%")
    print(f"  Limits:   {MAX_TRADES} trades/day | "
          f"stop after {MAX_LOSSES} losses")
    print(f"\n  [1]  LIVE trading (real orders on your account)")
    print(f"  [2]  Paper with real prices (no orders)")
    print(f"  [3]  Paper yfinance (no Tastytrade needed)")
    print(f"  [4]  Paper -- Combined v2 signal (NEW, validation only -- "
          f"see combined_signal.py)")
    print(f"  [5]  Paper -- Momentum signal, weekly options (NEW, validation "
          f"only -- see momentum_signal.py)")
    print(f"  [0]  Exit")
    print()

    choice = input("  Choice: ").strip()

    if choice == "1":
        print(f"\n  {R}WARNING: Real orders will be placed{X}")
        print(f"  {R}Real money at risk{X}")
        confirm = input("  Type YES to confirm: ").strip().upper()
        if confirm == "YES":
            try:
                asyncio.run(main_async(paper_mode=False))
            except KeyboardInterrupt:
                print("\n  Stopped")
        else:
            print("  Cancelled")

    elif choice == "2":
        print(f"\n  Paper mode -- real prices, no orders")
        try:
            asyncio.run(main_async(paper_mode=True))
        except KeyboardInterrupt:
            print("\n  Stopped")

    elif choice == "3":
        global PAPER_MODE
        PAPER_MODE = True
        scalper    = Scalper()
        try:
            scalper.run_paper_yfinance()
        except KeyboardInterrupt:
            print("\n  Stopped")
            scalper.save_log()
            print(f"\n  Day P&L: ${scalper.stats.pnl:+.2f}")
            print(f"  Trades:  {scalper.stats.trades} "
                  f"(W:{scalper.stats.wins} L:{scalper.stats.losses})")

    elif choice == "4":
        if not COMBINED_SIGNAL_AVAILABLE:
            print(f"  {R}combined_signal.py not found -- can't run this mode{X}")
            return
        PAPER_MODE = True
        scalper = Scalper(log_prefix="scalper_v2")
        try:
            scalper.run_paper_combined_v2()
        except KeyboardInterrupt:
            print("\n  Stopped")
            scalper.save_log()
            print(f"\n  Day P&L: ${scalper.stats.pnl:+.2f}")
            print(f"  Trades:  {scalper.stats.trades} "
                  f"(W:{scalper.stats.wins} L:{scalper.stats.losses})")
            print(f"\n  Logged to scalper_v2_{date.today()}.xlsx for review "
                  f"-- this signal needs 30+ real trades before it's "
                  f"validated, see today's backtest discussion.")

    elif choice == "5":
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
