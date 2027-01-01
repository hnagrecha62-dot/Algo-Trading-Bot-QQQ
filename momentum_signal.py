"""
momentum_signal.py -- live/paper version of the momentum+regime design
validated in backtest_momentum_qqq.py on 6 weeks of real Tastytrade
1-min QQQ bars (20 trading days): 0.101% threshold, weekly-dated options,
PF 1.50, +$78,604 on $2,000 start. Still a small sample vs. the India
system's 2.5-year validation -- keep treating this as promising, not proven.

Pure momentum entry (price moved >= MOMENTUM_PCT over LOOKBACK_BARS 1-min
bars), gated by the same trend_strength regime filter used in
combined_signal.py -- NOT the 9-condition confluence filter, deliberately
looser so it fires far more often (the backtest saw ~50+/day vs
combined_signal's ~2/week).

IMPORTANT, carried over from the backtest finding: this only worked
priced as a WEEKLY option -- 0DTE decay was too fast for this signal to
survive. scalper.py's existing OTM strike/expiry selection path is
0DTE-oriented; this module only returns the entry decision (direction/
spot/speed) exactly like combined_signal.py does, so whatever wires it
up live must route it to weekly-expiry contracts, not the 0DTE chain the
other modes use.

Only 1 real week of backtested history exists for this (yfinance's free
limit) -- this paper mode exists specifically to accumulate real weeks
of evidence before any real-money decision, same purpose as
combined_signal's validation mode.
"""

import numpy as np
import pandas as pd
import yfinance as yf

LOOKBACK_BARS = 3
REGIME_LOOKBACK_MIN = 20
REGIME_CHOP_THRESHOLD = 0.03
MIN_TREND_STRENGTH = 0.45
OPEN_BLOCK_MIN = 15
NO_NEW_ENTRY_BEFORE_CLOSE_MIN = 15

_last_signal_bar_time = None


def trend_strength(highs, lows, opens, closes):
    if len(highs) < REGIME_LOOKBACK_MIN:
        return 0.0
    high, low = float(np.max(highs)), float(np.min(lows))
    open_, close_ = float(opens[0]), float(closes[-1])
    range_pct = (high - low) / open_ * 100 if open_ > 0 else 0
    if range_pct < REGIME_CHOP_THRESHOLD:
        return 0.0
    net_move = abs(close_ - open_) / open_ * 100
    return net_move / range_pct if range_pct > 0 else 0.0


def get_momentum_signal(symbol: str = "QQQ", momentum_pct: float = 0.101) -> dict:
    """
    Polls yfinance for the day's 1-min bars so far. Returns a mover dict
    ({"symbol","direction","current","speed"}) on a fresh bar whose
    LOOKBACK_BARS %% move exceeds momentum_pct AND whose trailing
    REGIME_LOOKBACK_MIN-bar trend_strength clears MIN_TREND_STRENGTH.
    Returns None otherwise, including re-checks of an already-signaled
    bar (mirrors combined_signal.py's de-dupe behavior).
    """
    global _last_signal_bar_time
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="1d", interval="1m")
        if hist.empty or len(hist) < max(REGIME_LOOKBACK_MIN, LOOKBACK_BARS) + 2:
            return None

        i = len(hist) - 1
        ts = hist.index[i]
        if _last_signal_bar_time == ts:
            return None

        minutes_since_open = (ts.hour * 60 + ts.minute) - (9 * 60 + 30)
        minutes_to_close = max(0.0, (16 * 60) - (ts.hour * 60 + ts.minute))
        if minutes_since_open < OPEN_BLOCK_MIN or minutes_to_close < NO_NEW_ENTRY_BEFORE_CLOSE_MIN:
            return None

        closes = hist["Close"].values
        past = closes[i - LOOKBACK_BARS]
        now = closes[i]
        if past <= 0:
            return None
        pct_move = (now - past) / past * 100
        if abs(pct_move) < momentum_pct:
            return None

        window = hist.iloc[max(0, i - REGIME_LOOKBACK_MIN + 1):i + 1]
        ts_strength = trend_strength(window["High"].values, window["Low"].values,
                                      window["Open"].values, window["Close"].values)
        if ts_strength < MIN_TREND_STRENGTH:
            return None

        _last_signal_bar_time = ts
        return {
            "symbol": symbol,
            "direction": "CALL" if pct_move > 0 else "PUT",
            "current": float(now),
            "speed": float(abs(pct_move)),
        }
    except Exception:
        return None
