"""
scalper.py — QQQ momentum scalper execution engine.

Modes:
  [1] Live trading (real orders, native Tastytrade streaming)
  [2] Paper trading (real prices via native feed, no real orders)
  [3] Paper yfinance (fully offline practice mode, no Tastytrade needed)

Safety rules baked in:
  - No code path here ever deposits or withdraws from the account.
  - MIN_PREMIUM floor enforced on every path so a worthless option
    is never bought.
  - Trailing Stop Manager (update_price/TRAILING_LEVELS) reacts to
    every price tick instantly and is NEVER gated by an AI call.
"""

import os
import sys
import time
import asyncio
from datetime import datetime, date
from dataclasses import dataclass, field
from typing import Optional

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
UT_BOT_ENABLED            = True
UT_BOT_START              = (8, 30)   # CST market open
UT_BOT_END                = (10, 30)  # first ~2 hours only -- trend moves
                                       # are far more common right after
                                       # open than mid-day chop
UT_BOT_MIN_TREND_STRENGTH = 0.5       # only trust UT Bot when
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

# ─────────────────────────────────────────
# SETTINGS
# ─────────────────────────────────────────

SYMBOLS       = ["QQQ"]
SPEED_PCT     = 0.15       # % move to trigger a signal
LOOKBACK      = 3          # minutes
OTM_STRIKES   = 1          # strikes OTM to trade

MIN_PREMIUM   = 0.50       # never buy an option cheaper than this
MAX_CONTRACTS = 5
CONTRACTS     = 0          # 0 = auto-size from CAPITAL_PCT / risk manager

CUTOFF_HOUR   = 14         # 2:55pm CST — no new entries after this
CUTOFF_MIN    = 55

TRAILING_LEVELS = [
    (0.20, 0.00),   # +20% profit -> move SL to breakeven
    (0.40, 0.20),   # +40% -> lock +20%
    (0.60, 0.40),
    (0.90, 0.60),
    (1.20, 0.90),
    (1.50, 1.20),
    (2.00, 1.50),   # +200% -> lock +150%
]
HARD_SL     = 0.20
MAX_TRADES  = 10
MAX_LOSSES  = 2
SCAN_SECS   = 15

CAPITAL      = 500
CAPITAL_PCT  = 0.70

PAPER_MODE = False

G = "\033[92m"; R = "\033[91m"
Y = "\033[93m"; W = "\033[1m"; X = "\033[0m"


def pr(msg, col=X):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"  {col}[{ts}] {msg}{X}")


# ─────────────────────────────────────────
# SIGNAL DETECTION
# ─────────────────────────────────────────

def get_price_speed(symbol: str) -> Optional[dict]:
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="1d", interval="1m")
        if hist.empty or len(hist) < LOOKBACK:
            return None
        current = float(hist["Close"].iloc[-1])
        past = float(hist["Close"].iloc[-LOOKBACK])
        if past <= 0:
            return None
        speed = (current - past) / past * 100
        return {
            "symbol": symbol,
            "speed": round(speed, 3),
            "direction": "CALL" if speed > 0 else "PUT",
            "current": current,
        }
    except Exception as e:
        pr(f"Price fetch error for {symbol}: {e}", Y)
        return None


def find_fastest_mover() -> Optional[dict]:
    """Yahoo-finance fallback path (offline practice / tasty_data unavailable)."""
    best = None
    for symbol in SYMBOLS:
        data = get_price_speed(symbol)
        if data and abs(data["speed"]) >= SPEED_PCT:
            if best is None or abs(data["speed"]) > abs(best["speed"]):
                best = data
    return best


def find_fastest_mover_live(buffer) -> Optional[dict]:
    """Native Tastytrade path -- instant read off the warm in-memory
    price buffer kept full by tasty_data.stream_underlying(). No
    network call on this path at all."""
    data = buffer.speed_pct(LOOKBACK)
    if data and abs(data["speed"]) >= SPEED_PCT:
        return data
    return None


# ─────────────────────────────────────────
# OPTION PRICING (yfinance fallback path)
# ─────────────────────────────────────────

def get_option_price(symbol: str, direction: str, stock_price: float) -> dict:
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        expiries = ticker.options
        if not expiries:
            return {}
        chain = ticker.option_chain(expiries[0])
        table = chain.calls if direction == "CALL" else chain.puts
        table = table.copy()
        table["diff"] = abs(table["strike"] - stock_price)
        row = table.sort_values("diff").iloc[OTM_STRIKES]
        premium = float(row.get("lastPrice", 0) or 0)
        if premium < MIN_PREMIUM:
            return {}
        return {
            "expiry": expiries[0],
            "strike": float(row["strike"]),
            "premium": premium,
            "tt_sym": "",
            "volume": int(row.get("volume", 0) or 0),
        }
    except Exception as e:
        pr(f"Option price error: {e}", Y)
        return {}


# ─────────────────────────────────────────
# ORDER PLACEMENT
# ─────────────────────────────────────────

async def place_order(session, account_number: str, tt_sym: str,
                       quantity: int, action: str = "Buy to Open") -> bool:
    try:
        from tastytrade import Account
        from tastytrade.order import NewOrder, OrderAction, OrderTimeInForce, OrderType, Leg
        from decimal import Decimal

        account = await Account.a_get(session, account_number)
        leg = Leg(
            instrument_type="Equity Option",
            symbol=tt_sym,
            action=OrderAction.BUY_TO_OPEN if "Buy" in action else OrderAction.SELL_TO_CLOSE,
            quantity=Decimal(quantity),
        )
        order = NewOrder(
            time_in_force=OrderTimeInForce.DAY,
            order_type=OrderType.MARKET,
            legs=[leg],
        )
        result = await account.a_place_order(session, order, dry_run=PAPER_MODE)
        return result is not None
    except Exception as e:
        pr(f"Order placement error: {e}", R)
        return False


# ─────────────────────────────────────────
# STATE
# ─────────────────────────────────────────

@dataclass
class Trade:
    symbol: str
    direction: str
    tt_sym: str
    entry_premium: float
    entry_time: datetime
    current_price: float = 0.0
    peak_price: float = 0.0
    current_sl: float = 0.0
    sl_locked_pct: float = -100.0
    peak_profit_pct: float = 0.0
    contracts: int = 1

    @property
    def pnl_pct(self) -> float:
        if self.entry_premium <= 0:
            return 0.0
        return (self.current_price - self.entry_premium) / self.entry_premium

    @property
    def pnl_dollars(self) -> float:
        return (self.current_price - self.entry_premium) * self.contracts * 100


@dataclass
class DayStats:
    trades: int = 0
    wins: int = 0
    losses: int = 0
    pnl: float = 0.0
    stopped: bool = False
    log: list = field(default_factory=list)


# ─────────────────────────────────────────
# SCALPER
# ─────────────────────────────────────────

class Scalper:
    def __init__(self, session=None, account_number: str = ""):
        self.session        = session
        self.account_number = account_number
        self.position        = None
        self.stats          = DayStats()
        self.running        = False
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
            sl_dist   = p.entry_premium - p.entry_premium*(1-HARD_SL)
            curr_dist = max(0, p.entry_premium - p.current_price)
            sl_bar_n  = int(min(100, curr_dist/sl_dist*100 if sl_dist>0 else 0)/5)
            sl_bar    = f"{R}{'█'*sl_bar_n}{'░'*(20-sl_bar_n)}{X}"

            print(f"\n  {'─'*55}")
            print(f"  {W}OPEN: {p.symbol} {p.direction} | {p.tt_sym}{X}")
            print(f"  {'─'*55}")
            print(f"  Entry:    ${p.entry_premium:.2f}")
            print(f"  Current:  {col}${p.current_price:.2f} ({pct:+.1f}%){X}")
            print(f"  Peak:     {G}${p.peak_price:.2f} (+{pk_pct:.1f}%){X}")
            print(f"  Hard SL:  {R}${p.entry_premium*(1-HARD_SL):.2f} "
                  f"(-{HARD_SL*100:.0f}%){X}")
            print(f"  Curr SL:  {Y}${p.current_sl:.2f} "
                  f"({'BE' if sl_pct >= 0 else 'initial'} {sl_pct:+.0f}%){X}")
            print(f"  P&L:      {col}${p.pnl_dollars:+.2f}{X}")
            print(f"  Time:     {elapsed}s in trade")
            print()
            print(f"  P&L  [{bar}] {col}{pct:+.1f}%{X}")
            print(f"  Risk [{sl_bar}] to hard SL")

            for trigger, sl_level in TRAILING_LEVELS:
                if p.peak_profit_pct < trigger:
                    needed = (trigger - p.peak_profit_pct) * 100
                    print(f"\n  Next: +{needed:.0f}% more -> "
                          f"SL locks at +{sl_level*100:.0f}%")
                    break

        else:
            if self.stats.stopped:
                print(f"\n  {R}STOPPED -- {MAX_LOSSES} losses today{X}")
            else:
                print(f"\n  Scanning QQQ for {SPEED_PCT}%+ move...")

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

            self.current_sl = conditions.recommended_sl
            pr(f"AI approved: SL adjusted to {self.current_sl*100:.0f}%", G)
        else:
            self.current_sl = HARD_SL

        premium = opt["premium"]
        if self.brain and conditions.recommended_contracts:
            contracts = conditions.recommended_contracts
        elif CONTRACTS == 0:
            budget    = CAPITAL * CAPITAL_PCT
            contracts = max(1, int(budget / (premium * 100)))
            contracts = min(contracts, MAX_CONTRACTS)
        else:
            contracts = CONTRACTS

        invested = premium * contracts * 100

        success = await place_order(
            self.session, self.account_number, opt["tt_sym"],
            contracts, "Buy to Open"
        ) if self.session else True

        if not success:
            pr("Order placement failed", R)
            return False

        self.position = Trade(
            symbol=mover["symbol"],
            direction=mover["direction"],
            tt_sym=opt["tt_sym"],
            entry_premium=premium,
            entry_time=datetime.now(),
            current_price=premium,
            peak_price=premium,
            current_sl=premium * (1 - self.current_sl),
            contracts=contracts,
        )
        self.stats.trades += 1
        pr(f"OPENED: {mover['symbol']} {mover['direction']} "
           f"{contracts}x @ ${premium:.2f} (${invested:.0f})", G)
        return True

    def update_price(self, price: float) -> Optional[str]:
        """
        Trailing Stop Manager. Called on every price tick. Deliberately
        has NO AI/LLM call anywhere in this path -- it must react
        instantly to protect capital.
        """
        p = self.position
        if not p:
            return None

        p.current_price = price
        if price > p.peak_price:
            p.peak_price = price

        p.peak_profit_pct = (p.peak_price - p.entry_premium) / p.entry_premium

        for trigger, sl_level in sorted(TRAILING_LEVELS, reverse=True):
            if p.peak_profit_pct >= trigger:
                new_sl = p.entry_premium * (1 + sl_level)
                if new_sl > p.current_sl:
                    old_sl = p.current_sl
                    p.current_sl = new_sl
                    p.sl_locked_pct = sl_level * 100
                    pr(f"TRAILING SL: ${old_sl:.2f} -> "
                       f"${new_sl:.2f} (+{sl_level*100:.0f}% locked)", G)
                break

        if price <= p.current_sl:
            if p.sl_locked_pct >= 0:
                return f"TRAILING SL (+{p.sl_locked_pct:.0f}% locked)"
            return "TRAILING SL (breakeven)" if p.sl_locked_pct == 0 else "HARD STOP LOSS"

        return None

    async def close_trade(self, session, price: float, reason: str):
        p = self.position
        if not p:
            return

        success = await place_order(
            session, self.account_number, p.tt_sym,
            p.contracts, "Sell to Close"
        ) if session else True

        pnl = (price - p.entry_premium) * p.contracts * 100
        pnl_pct = (price - p.entry_premium) / p.entry_premium * 100
        self.stats.pnl += pnl
        if pnl >= 0:
            self.stats.wins += 1
        else:
            self.stats.losses += 1

        self.stats.log.append({
            "symbol": p.symbol, "direction": p.direction,
            "entry": p.entry_premium, "exit": price,
            "pnl": pnl, "pnl_pct": pnl_pct, "reason": reason,
        })

        if self.brain:
            if pnl >= 0:
                self.brain.record_win(pnl)
            else:
                self.brain.record_loss(pnl)
                if self.brain.risk.kill_switch:
                    pr(f"RISK KILL SWITCH: {self.brain.risk.kill_reason} "
                       f"-- stopping for the day", R)
                    self.stats.stopped = True

        if self.stats.losses >= MAX_LOSSES:
            self.stats.stopped = True

        self.position = None
        self.save_log()

    def save_log(self):
        if not self.stats.log:
            return
        try:
            import pandas as pd
            df   = pd.DataFrame(self.stats.log)
            path = os.path.join(SCRIPT_DIR, f"scalper_{date.today()}.xlsx")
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
    print(f"  Hard SL:  -{HARD_SL*100:.0f}%")
    print(f"  Trailing: locks profit at each level")
    for trigger, sl_level in TRAILING_LEVELS[:5]:
        print(f"    +{trigger*100:.0f}% profit -> SL locks at +{sl_level*100:.0f}%")
    print()
    print("  [1]  Live trading (real orders)")
    print("  [2]  Paper trading (real prices, no real orders)")
    print("  [3]  Paper yfinance (no Tastytrade needed)")
    print("  [0]  Exit")
    print()
    choice = input("  Choice: ").strip()

    if choice == "1":
        asyncio.run(main_async(paper_mode=False))
    elif choice == "2":
        asyncio.run(main_async(paper_mode=True))
    elif choice == "3":
        scalper = Scalper()
        scalper.run_paper_yfinance()
    else:
        print("  Exiting.")


if __name__ == "__main__":
    main()
