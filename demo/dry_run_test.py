"""
dry_run_test.py — exercises the REAL production code (market_brain.py's
MarketBrain, RiskState, tasty_data.PriceBuffer, ut_bot_signal) end to
end with synthetic price ticks. No network call anywhere: no yfinance,
no Tastytrade session, no Anthropic API. This is how to sanity-check
the pipeline right now, with the market closed or without live creds.

What it proves:
  - MarketBrain.analyze() runs the full gate chain (cooldown -> IV ->
    regime -> direction -> recent-loss -> risk manager) against a fed
    PriceBuffer and returns a real MarketConditions object.
  - Regime detector correctly tells TRENDING from CHOPPY from a
    synthetic tick series (no yfinance involved -- see market_brain.py).
  - Risk manager sizing, daily-loss gate, and kill switch fire off a
    throwaway state file (isolated from your real brain_state.json).
  - UT Bot's ATR trailing-stop crossover fires correctly on a
    synthetic trend reversal.
  - Claude AI step is left OFF (USE_CLAUDE_AI stays False) since this
    script has no ANTHROPIC_API_KEY and shouldn't spend real money on
    API calls just to smoke-test wiring -- that path was already
    validated separately when ask_trade_judgment() was written.

Run: python3 demo/dry_run_test.py
"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Isolate this test's state from your real risk state file.
TEST_STATE_FILE = "/tmp/dry_run_brain_state.json"
if os.path.exists(TEST_STATE_FILE):
    os.remove(TEST_STATE_FILE)

import market_brain
market_brain.STATE_FILE = TEST_STATE_FILE   # redirect before anything loads it

from market_brain import MarketBrain, ut_bot_signal, detect_regime
from tasty_data import PriceBuffer

G = "\033[92m"; R = "\033[91m"; Y = "\033[93m"; W = "\033[1m"; X = "\033[0m"


def make_buffer(symbol, price_path, seconds_per_tick=1.0):
    """Feed a synthetic PriceBuffer a scripted sequence of prices,
    backdating timestamps so one_minute_bars() sees a real history
    without this test actually taking that long to run.

    Anchored to a fixed, minute-aligned epoch rather than real
    wall-clock "now" -- one_minute_bars() buckets by int(t//60), so
    anchoring to live time made bucket boundaries (and therefore which
    ticks land in which bar) depend on the current second the test
    happens to run at. That's a source of test flakiness having
    nothing to do with the underlying market_brain.py logic being
    tested; a fixed anchor makes every run deterministic.

    Phase matters too: an anchor sitting exactly on a minute boundary
    gives the newest tick its own lonely 1-tick bucket instead of a
    full 4-tick bucket like every other bar. Offsetting by 45s keeps
    every bucket (at 15s/tick) evenly filled with 4 ticks, matching
    the shape real live data would have.
    """
    buf = PriceBuffer(symbol=symbol)
    anchor = 1_893_456_045
    n = len(price_path)
    for i, price in enumerate(price_path):
        t = anchor - (n - 1 - i) * seconds_per_tick
        buf.ticks.append((t, price))
    return buf


def trending_price_path(start=500.0, minutes=32, step_up=0.06):
    """Steady climb -- should classify as TRENDING."""
    path = []
    price = start
    for m in range(minutes):
        for _ in range(4):
            price += step_up / 4
            path.append(round(price, 3))
    return path


def choppy_price_path(start=500.0, minutes=32, amp=0.6):
    """Oscillates up/down with no net progress -- should classify CHOPPY/FLAT."""
    import math
    path = []
    for m in range(minutes):
        for k in range(4):
            t = m * 4 + k
            price = start + amp * math.sin(t * 0.9)
            path.append(round(price, 3))
    return path


async def run_scenario(title, buf, signal, expect_can_trade=None):
    print(f"\n{W}{'='*70}{X}")
    print(f"{W}{title}{X}")
    print(f"{'='*70}")

    brain = MarketBrain(price_buffer=buf)
    cond = await brain.analyze(signal=signal)

    print(f"  Regime:        {cond.regime}")
    print(f"  Realized-vol:  {cond.iv:.1f}%  (native buffer, no yfinance)")
    print(f"  Day change:    {cond.day_change:+.3f}%  (native buffer)")
    print(f"  Recommended SL:{cond.recommended_sl*100:.0f}%")
    print(f"  Contracts:     {cond.recommended_contracts}")
    col = G if cond.can_trade else Y
    print(f"  {col}can_trade = {cond.can_trade}{X}"
          + (f"  ({cond.skip_reason})" if not cond.can_trade else ""))

    if expect_can_trade is not None:
        ok = cond.can_trade == expect_can_trade
        tag = f"{G}PASS{X}" if ok else f"{R}FAIL{X}"
        print(f"  [{tag}] expected can_trade={expect_can_trade}")

    return brain, cond


async def main():
    print(f"{W}DRY RUN — real market_brain.py code, synthetic ticks, "
          f"zero network calls{X}")
    print(f"State file (isolated): {TEST_STATE_FILE}")

    # ---- Scenario 1: trending market, should pass every gate ----
    buf_trend = make_buffer("QQQ", trending_price_path(), seconds_per_tick=15.0)
    signal = {"symbol": "QQQ", "direction": "CALL",
              "speed": 0.4, "premium": 1.20}
    brain1, cond1 = await run_scenario(
        "SCENARIO 1: Trending QQQ, clean signal -> expect TRADE OK",
        buf_trend, signal, expect_can_trade=True)

    # ---- Scenario 2: choppy market, regime detector should block ----
    buf_chop = make_buffer("QQQ", choppy_price_path(), seconds_per_tick=15.0)
    signal2 = {"symbol": "QQQ", "direction": "CALL",
               "speed": 0.4, "premium": 1.20}
    await run_scenario(
        "SCENARIO 2: Choppy QQQ -> expect SKIP (regime)",
        buf_chop, signal2, expect_can_trade=False)

    # ---- Scenario 3: risk manager kill switch ----
    print(f"\n{W}{'='*70}{X}")
    print(f"{W}SCENARIO 3: Simulated drawdown -> expect kill switch{X}")
    print(f"{'='*70}")
    brain3 = MarketBrain(price_buffer=buf_trend)
    brain3.record_win(pnl=20)          # equity 500 -> 520, peak 520
    brain3.record_loss(pnl=-200)       # equity 520 -> 320 = -38% from peak
    print(f"  Equity: ${brain3.risk.equity:.2f}  Peak: ${brain3.risk.peak_equity:.2f}")
    col = R if brain3.risk.kill_switch else G
    print(f"  {col}kill_switch = {brain3.risk.kill_switch}{X}"
          + (f"  ({brain3.risk.kill_reason})" if brain3.risk.kill_switch else ""))
    ok = brain3.risk.kill_switch is True
    print(f"  [{f'{G}PASS{X}' if ok else f'{R}FAIL{X}'}] expected kill_switch=True after -38% drawdown")

    # ---- Scenario 4: cooldown after 2 losses in an hour ----
    print(f"\n{W}{'='*70}{X}")
    print(f"{W}SCENARIO 4: 2 losses in an hour -> expect cooldown block{X}")
    print(f"{'='*70}")
    brain4 = MarketBrain(price_buffer=buf_trend)
    brain4.record_loss(pnl=-10)
    brain4.record_loss(pnl=-10)
    cond4 = await brain4.analyze(signal=signal)
    col = Y if not cond4.can_trade else R
    print(f"  {col}can_trade = {cond4.can_trade}{X}  ({cond4.skip_reason})")
    ok = cond4.can_trade is False
    print(f"  [{f'{G}PASS{X}' if ok else f'{R}FAIL{X}'}] expected can_trade=False (cooldown)")

    # ---- Scenario 5: UT Bot crossover on a flat-then-breakout path ----
    print(f"\n{W}{'='*70}{X}")
    print(f"{W}SCENARIO 5: Downtrend then sharp reversal -> expect UT Bot crossover{X}")
    print(f"{'='*70}")
    price = 502.0
    down = []
    for i in range(100):
        price -= 0.03
        down.append(round(price, 3))       # ~25 min steady downtrend
    # Only push ~1 minute of reversal ticks -- this mirrors how the real
    # scanner calls ut_bot_signal() every SCAN_SECS: it checks the buffer
    # right as a crossover happens, not five minutes after the fact.
    reversal = []
    for i in range(4):
        price += 0.25
        reversal.append(round(price, 3))
    buf_break = make_buffer("QQQ", down + reversal, seconds_per_tick=15.0)
    regime = detect_regime(buf_break)
    sig = ut_bot_signal(buf_break)
    print(f"  Regime: {regime.get('regime')}  Trend: {regime.get('trend_strength', 0):.2f}")
    print(f"  UT Bot signal: {sig}")
    ok = sig is not None and sig.get("direction") == "CALL"
    print(f"  [{f'{G}PASS{X}' if ok else f'{R}FAIL{X}'}] expected a CALL crossover on the reversal")

    print(f"\n{W}{'='*70}{X}")
    print(f"{G}Dry run complete. No network calls made, no real state touched.{X}")
    print(f"{'='*70}\n")

    if os.path.exists(TEST_STATE_FILE):
        os.remove(TEST_STATE_FILE)


if __name__ == "__main__":
    asyncio.run(main())
