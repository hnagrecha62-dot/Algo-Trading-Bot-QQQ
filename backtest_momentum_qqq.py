"""
backtest_momentum_qqq.py -- QQQ counterpart to backtest_momentum_options.py:
same design (momentum entry gated by a trend_strength regime filter,
priced through real Black-Scholes option premiums, dynamic/tight
trailing-stop exit), applied to QQQ 0DTE options instead of Bank Nifty.

HONEST LIMITATION, stated up front: yfinance only serves 8 days of 1-min
history for free -- there is no way to get a multi-year real intraday
sample for QQQ without a paid data source (Polygon, Databento, etc.),
unlike Bank Nifty where NSE's free bhavcopy gave us 2.5+ real years.
Treat every number in this file as a small-sample sanity check, not
validated evidence -- the only way to really validate this is to let it
run in paper mode and accumulate real signals over weeks/months.
"""

import numpy as np
import pandas as pd
import yfinance as yf

LOOKBACK_BARS = 3            # 3 x 1-min bars
STRIKE_STEP = 1
CONTRACT_SIZE = 100
ASSUMED_DAYS_TO_EXPIRY = 1   # QQQ weekly/0DTE-style, unlike Bank Nifty's ~3
MIN_PREMIUM_PCT_OF_SPOT = 0.001
COMMISSION_PER_CONTRACT = 1.30   # round trip, typical US options discount broker
TIGHT_TRAIL_TRIGGER = 0.30
TIGHT_TRAIL = 0.10
RISK_PER_TRADE_PCT = 0.05
START_EQUITY = 2000.0           # USD -- round number for this sanity check
REGIME_WINDOW_BARS = 20
REGIME_CHOP_THRESHOLD = 0.03     # %% range -- QQQ per-bar range is tiny vs Bank Nifty
MIN_TREND_STRENGTH = 0.45


def bs_price(spot, strike, t_years, iv, is_call):
    import math
    if t_years <= 0 or iv <= 0:
        return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    d1 = (np.log(spot / strike) + 0.5 * iv ** 2 * t_years) / (iv * np.sqrt(t_years))
    d2 = d1 - iv * np.sqrt(t_years)
    cdf = lambda x: 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))
    if is_call:
        return spot * cdf(d1) - strike * cdf(d2)
    return strike * cdf(-d2) - spot * cdf(-d1)


def trend_strength_at(df, idx, window=REGIME_WINDOW_BARS):
    start = max(0, idx - window + 1)
    w = df.iloc[start:idx + 1]
    if len(w) < window:
        return 0.0
    high, low = w["High"].max(), w["Low"].min()
    open_, close_ = w["Close"].iloc[0], w["Close"].iloc[-1]
    range_pct = (high - low) / open_ * 100 if open_ > 0 else 0
    if range_pct < REGIME_CHOP_THRESHOLD:
        return 0.0
    net_move = abs(close_ - open_) / open_ * 100
    return net_move / range_pct if range_pct > 0 else 0.0


def rolling_realized_vol(df, window_min=390):
    log_ret = np.log(df["Close"] / df["Close"].shift(1))
    return log_ret.rolling(window_min).std() * np.sqrt(252 * 390)


def scan_momentum_signals(df, momentum_pct, lookback=LOOKBACK_BARS, min_trend_strength=None):
    closes = df["Close"].values
    idx = df.index
    signals = []
    for i in range(lookback, len(df)):
        past = closes[i - lookback]
        now = closes[i]
        if past <= 0:
            continue
        pct_move = (now - past) / past * 100
        if abs(pct_move) < momentum_pct:
            continue
        if min_trend_strength is not None and trend_strength_at(df, i) < min_trend_strength:
            continue
        signals.append({"timestamp": idx[i], "entry": now,
                         "signal": "CALL" if pct_move > 0 else "PUT", "pct_move": pct_move})
    return signals


def run_backtest(df, momentum_pct, min_trend_strength=None, risk_pct=RISK_PER_TRADE_PCT):
    signals = scan_momentum_signals(df, momentum_pct, min_trend_strength=min_trend_strength)
    print(f"QQQ momentum signals ({momentum_pct}%+ over {LOOKBACK_BARS} bars"
          f"{', regime-gated' if min_trend_strength else ''}): {len(signals)}")
    if not signals:
        return pd.DataFrame(), START_EQUITY

    vol = rolling_realized_vol(df).dropna()
    equity = START_EQUITY
    trades = []

    for sig in signals:
        ts = sig["timestamp"]
        vol_lookup = vol[vol.index <= ts]
        if vol_lookup.empty:
            continue
        iv = float(vol_lookup.iloc[-1])
        if iv <= 0 or np.isnan(iv):
            continue
        dynamic_sl = 0.15 if iv < 0.18 else (0.20 if iv < 0.25 else 0.28)

        spot = sig["entry"]
        is_call = sig["signal"] == "CALL"
        strike = round(spot) + 2 if is_call else round(spot) - 2

        future = df[df.index > ts]
        future = future[future.index.date == ts.date()]
        if future.empty:
            continue

        def t_years(elapsed_min):
            total_min = ASSUMED_DAYS_TO_EXPIRY * 390
            return max(total_min - elapsed_min, 1) / (390 * 252)

        entry_premium = bs_price(spot, strike, t_years(0), iv, is_call)
        if entry_premium < spot * MIN_PREMIUM_PCT_OF_SPOT:
            continue

        risk_amt = equity * risk_pct
        per_contract_risk = entry_premium * CONTRACT_SIZE * dynamic_sl
        contracts = max(1, int(risk_amt / per_contract_risk)) if per_contract_risk > 0 else 1
        contracts = min(contracts, 5)

        peak = entry_premium
        stop = entry_premium * (1 - dynamic_sl)
        exit_premium = None

        for fts, frow in future.iterrows():
            elapsed = (fts - ts).total_seconds() / 60
            premium = bs_price(frow["Close"], strike, t_years(elapsed), iv, is_call)
            if premium > peak:
                peak = premium
            peak_pct = (peak - entry_premium) / entry_premium
            new_stop = peak * (1 - TIGHT_TRAIL) if peak_pct >= TIGHT_TRAIL_TRIGGER else peak * (1 - dynamic_sl)
            if new_stop > stop:
                stop = new_stop
            is_last = fts == future.index[-1]
            if premium <= stop or is_last:
                exit_premium = premium
                break

        if exit_premium is None:
            continue

        pnl = (exit_premium - entry_premium) * contracts * CONTRACT_SIZE - 2 * COMMISSION_PER_CONTRACT * contracts
        equity += pnl
        trades.append({"timestamp": ts, "signal": sig["signal"], "entry_premium": entry_premium,
                        "exit_premium": exit_premium, "contracts": contracts, "pnl": pnl})

    return pd.DataFrame(trades), equity


def report(label, trades_df, final_equity):
    if trades_df.empty:
        print(f"[{label}] no trades"); return
    n = len(trades_df)
    wins = trades_df[trades_df["pnl"] > 0]
    losses = trades_df[trades_df["pnl"] <= 0]
    total_pnl = trades_df["pnl"].sum()
    win_rate = len(wins) / n * 100
    pf = wins["pnl"].sum() / abs(losses["pnl"].sum()) if len(losses) else float("inf")
    days = trades_df["timestamp"].dt.date.nunique()
    print(f"\n=== {label} ===")
    print(f"  Trades: {n} over {days} days (~{n/max(days,1):.1f}/day)")
    print(f"  Win rate: {win_rate:.1f}%   Profit factor: {pf:.2f}")
    print(f"  Total P&L: ${total_pnl:,.2f}   Avg/trade: ${total_pnl/n:,.2f}")
    print(f"  Final equity: ${final_equity:,.2f} (started ${START_EQUITY:,.0f})")


def load_tasty_history(path="qqq_tasty_1m_180d.json"):
    import json
    import pandas as pd
    with open(path) as f:
        raw = json.load(f)
    df = pd.DataFrame(raw)
    df["timestamp"] = pd.to_datetime(df["t"], unit="ms", utc=True).dt.tz_convert(None)
    df = df.rename(columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"})
    df = df.set_index("timestamp").sort_index()
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    return df[["Open", "High", "Low", "Close", "Volume"]]


if __name__ == "__main__":
    import sys
    if "--yfinance" in sys.argv:
        df = yf.Ticker("QQQ").history(period="8d", interval="1m")
        df.index = df.index.tz_localize(None)
    else:
        df = load_tasty_history()
    print(f"QQQ 1-min bars: {len(df)}, {df.index.min()} to {df.index.max()}")

    rets = (df["Close"].pct_change(LOOKBACK_BARS).abs() * 100).dropna()
    print(f"QQQ {LOOKBACK_BARS}-bar |%% move| distribution: median={rets.median():.3f}% "
          f"p75={rets.quantile(.75):.3f}% p90={rets.quantile(.90):.3f}%")

    for pct in [round(rets.quantile(.75), 3), round(rets.quantile(.90), 3)]:
        t, eq = run_backtest(df, momentum_pct=pct)
        report(f"momentum {pct}% (no filter)", t, eq)
        t2, eq2 = run_backtest(df, momentum_pct=pct, min_trend_strength=MIN_TREND_STRENGTH)
        report(f"momentum {pct}% (regime-gated)", t2, eq2)
