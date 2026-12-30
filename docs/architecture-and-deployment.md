# QQQ Scalper Bot — Architecture & Deployment Reference

Last updated: 2026-12-23. This doc exists because the cloud session's disk got reset and the working files were lost — this is the durable reference so the system doesn't have to be re-explained from scratch again. (It is also kept as a Claude project doc in "We bull" so it survives independently of this repo.)

## Files (all in one folder together)

- `market_brain.py` — the decision brain: regime/IV analysis, risk manager, Claude judgment layer, UT Bot signal.
- `scalper.py` — the execution engine: native Tastytrade streaming, order placement, trailing-stop ladder, main loop.
- `tasty_connect.py` — OAuth connector to Tastytrade (`tasty_connect.py` run standalone does first-time setup), `get_atm_option_price`, `get_account_equity` (live balance sync, read-only).
- `tasty_data.py` — `PriceBuffer` (native in-memory tick buffer) + `stream_underlying` (DXLink websocket feed) + `get_atm_option`. Zero yfinance anywhere in the live path.
- `dashboard/dashboard_mockup.html` — visual mockup of the live dashboard (Account panel, Claude AI Cost panel, agent pipeline status). **Still sample data, not wired to the real bot yet.**
- `demo/dry_run_test.py` — offline test harness. Runs the real `MarketBrain` class against synthetic price data. Zero network calls, works with no credentials, no market hours needed.

## The 10-agent pipeline

1. **Signal Scanner** (`scalper.py`) — reads the live native price buffer (no polling), speed-threshold trigger. UT Bot crossover (ATR trailing-stop trend signal) can substitute as the entry trigger, but only inside an 8:30-10:30 CST window AND only when the Regime Detector already agrees the market is trending (`UT_BOT_MIN_TREND_STRENGTH = 0.5`) — outside that gate it's the plain speed scanner.
2. **Cooldown Check** — blocks new entries after 2 losses in an hour.
3. **IV Analyzer** — realized volatility computed from the native buffer (NOT options-chain implied vol; Tastytrade's documented SDK surface doesn't expose greeks, so this is a disclosed proxy).
4. **Regime Detector** — TRENDING / WEAK_TREND / CHOPPY / FLAT, native buffer, no yfinance.
5. **Direction Filter** — day-change vs. signal direction, computed from buffer's oldest-vs-latest tick.
6. **Recent-Loss Check** — part of brain step chain.
7. **Risk Manager** — daily/weekly loss limits, drawdown kill switch (30% from peak), equity-based position sizing. `RiskState` persists to `brain_state.json`, resyncs to real balance via `get_account_equity()`.
8. **Claude Judgment Layer** — the ONLY agent that calls an LLM. Fires once per qualifying candidate (funnel design, not per-node), structured tool-use output (`TRADE`/`SKIP`/`REDUCE_SIZE`), can only make a trade MORE conservative, never override a deterministic SKIP. Hard caps: `MAX_CLAUDE_CALLS_PER_DAY = 30`, `MAX_CLAUDE_COST_PER_DAY_USD = 5.00`. Off by default (`USE_CLAUDE_AI = False`).
9. **Execution** — real Tastytrade order placement via `place_order()`.
10. **Trailing Stop Manager** — the `TRAILING_LEVELS` ladder on option premium. Deliberately NEVER AI-gated — reacts to every price tick instantly, no LLM call could ever sit in this path.

## Hard safety rules baked into the code

- No script/agent can ever deposit or withdraw from the Tastytrade account — confirmed the SDK doesn't even expose such a method; only `get_balances`/`get_history`/`get_positions`/order placement exist.
- Claude layer can only SKIP or tighten a stop-loss, never approve a trade the deterministic gates already rejected.
- API keys/secrets load from environment variables (`TASTY_CLIENT_SECRET`, `ANTHROPIC_API_KEY`) — never hardcoded in source.
- `MIN_PREMIUM = 0.50` floor enforced on every path (native and fallback) so a worthless option never gets bought.

## Deployment — this must run on YOUR machine, not in a cloud sandbox

A cloud coding session like the one that wrote this has no network path to your real Tastytrade account and no credentials — it's where code gets written and tested, never where it runs live. To actually run it:

1. **Local machine/VM**: any always-on computer you control (your own PC left running, or a small cloud VM/VPS you rent). Python 3.10+.
2. **Install deps**: `pip install tastytrade httpx anthropic pandas openpyxl` (anthropic/pandas/openpyxl only needed if using the Claude layer / Excel trade logs).
3. **One-time Tastytrade OAuth setup**: run `python3 tasty_connect.py` → option `[1]` first-time setup → follow the browser login flow. This saves a refresh token locally (`TOKEN_FILE`) so `scalper.py` doesn't need interactive login again.
4. **Set environment variables** (never hardcode): `export TASTY_CLIENT_SECRET=...` (regenerate this on developer.tastytrade.com if you ever had one hardcoded and exposed — treat that value as compromised), and `export ANTHROPIC_API_KEY=...` only if turning on `USE_CLAUDE_AI`.
5. **Sanity check first, no credentials needed**: `python3 demo/dry_run_test.py` — exercises the real `MarketBrain` logic against synthetic data, confirms the safety gates (regime block, kill switch, cooldown, UT Bot crossover) all fire correctly before touching anything real.
6. **Paper trade before live**: `scalper.py`'s menu has a paper mode — run that first, watch it behave for at least several sessions, before flipping to live money.
7. **Go live**: `python3 scalper.py` → connects via `Session`/`Account`, `Scalper.__init__` wires the native `PriceBuffer` into both the streaming feed and `MarketBrain`, equity gets synced from `get_account_equity()` at startup (live balance, not the hardcoded $500 fallback) and every 10 minutes while flat. `run_live()` launches the background DXLink stream task plus the main scan/trade loop.
8. **Keep it running**: this needs to run as a long-lived process during market hours — use `tmux`/`screen`, or a systemd service / supervisor, so it survives your terminal closing. Nothing in this codebase handles that process-supervision piece yet — it's a plain long-running Python script today.

## Known gaps — still honest pending items, not yet built

- Dashboard is a visual mockup only; the separate 5s-refresh reader process that pulls real state from `brain_state.json` + Tastytrade `get_balances()` into it was never built.
- The "click Start each morning to arm the bot" automation (the daily-authorization touchpoint we designed) was never implemented — right now, running `scalper.py` itself is the only "start" trigger.
- Broad multi-symbol scanning beyond QQQ, news/sentiment integration, and a proper backtested strategy-research pipeline were explicitly deferred and never started.
- `get_account_equity()`'s exact Tastytrade SDK field name was based on documentation, not a live-tested call from this sandbox (no network path to test it here) — first live run should be watched closely for the sync log line.
