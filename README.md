# Algo Trading Bot — QQQ Scalper

**Live dashboard:** https://claude.ai/artifact/3mTgngt3wQzppiVXsbPiNi
(`qqq_trading_floor.html` in this repo is a static snapshot of the same page —
open the link above for the real-time version.)

A QQQ options scalper with an AI-adaptive risk/decision layer, native
Tastytrade market data (no yfinance in the live path), and a budget-capped
Claude judgment layer as one advisory step in a larger deterministic pipeline.

**This is not a build-and-forget bot.** Read `docs/architecture-and-deployment.md`
before running anything live.

## Files

- `market_brain.py` — the decision brain: IV/regime analysis (native buffer,
  no yfinance), risk manager (daily/weekly loss limits, drawdown kill switch,
  equity-based sizing), UT Bot ATR-crossover signal, Claude judgment layer
  (budget-capped, advisory-only, can only make a trade *more* conservative).
- `scalper.py` — the execution engine: native Tastytrade DXLink streaming,
  order placement, the trailing-stop-on-premium ladder (deliberately never
  AI-gated), the main scan/trade loop.
- `tasty_connect.py` — Tastytrade OAuth connector, native option-chain
  lookup, read-only live account equity sync (`get_account_equity`).
- `tasty_data.py` — `PriceBuffer` (in-memory rolling tick buffer) +
  `stream_underlying` (DXLink websocket feed), zero yfinance.
- `dashboard/dashboard_mockup.html` — visual mockup of the live dashboard.
  **Currently static sample data, not wired to the real bot's state yet.**
- `demo/dry_run_test.py` — offline smoke test. Exercises the real
  `MarketBrain` class against synthetic data. Zero network calls, zero
  credentials needed, works with the market closed.
- `docs/architecture-and-deployment.md` — the full architecture reference
  and deployment steps.

## Quick start

```bash
pip install tastytrade httpx anthropic pandas openpyxl
python3 demo/dry_run_test.py          # sanity check, no credentials needed
python3 tasty_connect.py              # one-time OAuth setup (option 1)
python3 scalper.py                    # choose live / paper / offline-paper
```

## Non-negotiable safety rules baked into the code

- No script or agent can ever deposit or withdraw from the Tastytrade
  account — confirmed the SDK doesn't even expose such a method.
- The Claude judgment layer can only SKIP a trade or tighten its
  stop-loss, never override a deterministic SKIP or widen a stop.
- The Trailing Stop Manager is never gated by an AI call — it reacts
  to every price tick instantly.
- Secrets (`TASTY_CLIENT_SECRET`, `ANTHROPIC_API_KEY`) load from
  environment variables only, never hardcoded in source.

## Known gaps (honest, not yet built)

- The dashboard reader process (pulling `brain_state.json` + live
  Tastytrade balance into the dashboard every 5s) doesn't exist yet —
  the dashboard HTML is a static mockup.
- The "click Start each morning" daily-arm automation was never built.
- Broad multi-symbol scanning, news/sentiment integration, and a
  backtested strategy-research pipeline are all still deferred.
