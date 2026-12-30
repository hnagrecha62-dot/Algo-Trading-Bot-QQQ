"""
tasty_data.py — Native Tastytrade market data layer.

Replaces the yfinance-dependent pieces of scalper.py / market_brain.py
(get_price_speed, get_option_price, get_current_iv's chain lookup) with
Tastytrade's own DXLink streaming feed. No Yahoo Finance anywhere in
this module.

Why streaming instead of polling: the old design polled Yahoo every
SCAN_SECS (15s) and made several separate blocking REST calls per
cycle. This module keeps one continuous DXLink subscription on the
underlying open and maintains a rolling buffer of recent ticks in
memory -- "speed over N minutes" becomes an instant lookup against
that buffer instead of a fresh network call every time it's checked.
"""

import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

G = "\033[92m"; R = "\033[91m"
Y = "\033[93m"; W = "\033[1m"; X = "\033[0m"


def pr(msg, col=X):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"  {col}[DATA] {msg}{X}")


# ─────────────────────────────────────────
# ROLLING PRICE BUFFER
# ─────────────────────────────────────────

@dataclass
class PriceBuffer:
    """Holds recent (timestamp, mid_price) ticks for one symbol, fed by
    a live DXLink subscription. Thread/task-safe enough for a single
    asyncio event loop (no cross-thread access)."""
    symbol: str
    max_age_secs: int = 600  # keep 10 minutes of ticks, plenty for a 3min lookback
    ticks: deque = field(default_factory=deque)

    def add(self, price: float):
        now = time.time()
        self.ticks.append((now, price))
        cutoff = now - self.max_age_secs
        while self.ticks and self.ticks[0][0] < cutoff:
            self.ticks.popleft()

    def last_price(self) -> float:
        return self.ticks[-1][1] if self.ticks else 0.0

    def speed_pct(self, lookback_minutes: float) -> Optional[dict]:
        """Mirrors the old get_price_speed() return shape, computed
        from the in-memory buffer instead of a fresh yfinance call."""
        if len(self.ticks) < 2:
            return None
        now_t, current = self.ticks[-1]
        target_t = now_t - lookback_minutes * 60
        # find the earliest tick at/after target_t (closest to N minutes ago)
        past = None
        for t, p in self.ticks:
            if t >= target_t:
                past = p
                break
        if past is None:
            past = self.ticks[0][1]
        if past <= 0:
            return None
        speed = (current - past) / past * 100
        return {
            "symbol": self.symbol,
            "speed": round(speed, 3),
            "direction": "CALL" if speed > 0 else "PUT",
            "current": current,
        }

    def one_minute_bars(self, minutes: int = 30) -> list:
        """Bucket raw ticks into 1-minute OHLC-ish bars (close-only,
        good enough for the regime detector's range/trend math)."""
        if not self.ticks:
            return []
        buckets = {}
        for t, p in self.ticks:
            bucket = int(t // 60)
            lo, hi = buckets.get(bucket, (p, p))
            buckets[bucket] = (min(lo, p), max(hi, p))
        keys = sorted(buckets.keys())[-minutes:]
        bars = []
        for k in keys:
            lo, hi = buckets[k]
            bars.append({"low": lo, "high": hi})
        return bars


# ─────────────────────────────────────────
# LIVE STREAMING (feeds the buffer continuously)
# ─────────────────────────────────────────

async def stream_underlying(session, symbol: str, buffer: PriceBuffer, stop_flag: dict):
    """
    Long-running task: keeps one DXLink subscription open on `symbol`
    and pushes every quote mid-price into `buffer`. Runs until
    stop_flag["stop"] is set True.
    """
    from tastytrade import DXLinkStreamer
    from tastytrade.dxfeed import Quote

    while not stop_flag.get("stop"):
        try:
            async with DXLinkStreamer(session) as streamer:
                await streamer.subscribe(Quote, [symbol])
                pr(f"Streaming underlying: {symbol}", Y)
                async for quote in streamer.listen(Quote):
                    if stop_flag.get("stop"):
                        break
                    bid = float(getattr(quote, "bid_price", 0) or 0)
                    ask = float(getattr(quote, "ask_price", 0) or 0)
                    if bid > 0 and ask > 0:
                        buffer.add(round((bid + ask) / 2, 4))
        except Exception as e:
            pr(f"Underlying stream error: {e} -- reconnecting in 3s", Y)
            import asyncio
            await asyncio.sleep(3)


# ─────────────────────────────────────────
# OPTION LOOKUP + PRICE (native Tastytrade, no yfinance)
# ─────────────────────────────────────────

async def get_atm_option(session, symbol: str, direction: str, stock_price: float) -> dict:
    """
    Native-Tastytrade replacement for scalper.get_option_price().
    Returns the same shape: {expiry, strike, premium, tt_sym, volume}
    (volume is not available from this path so it's reported as -1 --
    callers should not gate on it the way the old yfinance path did).
    """
    from tasty_connect import get_atm_option_price

    try:
        strike, premium, tt_sym = await get_atm_option_price(session, symbol, stock_price, direction)
        if not tt_sym or premium <= 0:
            return {}
        return {
            "expiry": "",       # not returned by get_atm_option_price; fine, tt_sym has it encoded
            "strike": strike,
            "premium": premium,
            "bid": premium, "ask": premium,  # atm helper only returns mid; good enough for sizing
            "tt_sym": tt_sym,
            "volume": -1,
        }
    except Exception as e:
        pr(f"Option lookup error: {e}", R)
        return {}
