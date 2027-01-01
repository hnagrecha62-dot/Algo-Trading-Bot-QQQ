"""
run_momentum_paper.py -- non-interactive launcher for Windows Task
Scheduler. Runs scalper.py's mode [5] (momentum+regime signal, weekly
options, forced paper, validation-only) with no menu prompts, so it can
be scheduled unattended.

Self-exits once the market closes for the day (same 15:05 CST check as
run_combined_v2_paper.py) -- no separate "stop" task is needed, just one
daily "start" trigger.

This NEVER places real orders -- PAPER_MODE is hardcoded True in
run_paper_momentum regardless of anything else.
"""

import scalper

if __name__ == "__main__":
    scalper.PAPER_MODE = True
    s = scalper.Scalper(log_prefix="scalper_momentum")
    try:
        s.run_paper_momentum()
    except KeyboardInterrupt:
        s.save_log()
    print(f"\n  Day P&L: ${s.stats.pnl:+.2f}")
    print(f"  Trades:  {s.stats.trades} (W:{s.stats.wins} L:{s.stats.losses})")
