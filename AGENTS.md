# Auto_Trader — Project Memory

This file is the persistent reference for work on **Auto_Trader**. Its purpose is
to fix and preserve the correctness of the live execution path, not to add new
strategy features opportunistically.

## Mission

Auto_Trader is a live/paper algorithmic options trader implementing the
**Premarket Retest Strategy** on QQQ/SPY. The active engineering goal is:
make execution match the written rules exactly, verify it with tests, and never
let logging or order submission masquerade as correct behavior.

## Authoritative sources (read before changing behavior)

1. `Premarket Retest Strategy — Automation Report.html` — the rule spec
   (5-minute confirmation, wick retest, close-based stop, HOD/LOD target,
   09:35–11:00 window, no chasing, runner rules).
2. `to_do.md` — the user's review of the oct-21 live trades. Untracked; treat as
   user-authored analysis, not settled fact. Verify every claim against code
   and `logs/`.
3. `logs/trades.json`, `logs/trades.csv`, `logs/live_trader.log` — the evidence
   base for execution bugs.
4. The user's verbal "oct-18 bot spec": 5m close confirmation, close-based
   stop (wicks hold), T1 at HOD/LOD on touch, prior-5m runner trail,
   09:35–11:00 entries, max 1–2 trades/day, no trade after a loss,
   QQQ/SPY-only default universe, hard 15:30 ET flatten.

## Non-negotiable execution invariants

Do not regress these without an explicit user decision:

- **Confirmation** uses a *completed 5-minute close* through the level, plus a
  buffer. Never a 1-minute close.
- **Retest** requires an actual wick touch of the level, penetration capped, and
  a close back on the breakout side.
- **Initial stop** is always `level - 0.05` (LONG) / `level + 0.05` (SHORT).
  Never on the wrong side.
- **Pre-T1 stop trigger** is the first completed 5-minute close through the
  stop. Wicks do not stop the trade out.
- **Blow-through backup**: an intrabar breach deeper than `0.5 × ATR` beyond the
  stop exits immediately (gap protection).
- **T1** trims 50% on the first bar extreme that prints the session HOD/LOD,
  not on a close. Stop then moves to breakeven.
- **Runner** trails the prior completed 5-minute low (long) / high (short), with
  a 9-EMA assist, never below/above breakeven.
- **T2** closes the runner at the HOD/LOD plus `0.5 × premarket range`
  (the "1.5× range extension" from the level).
- **No 30-minute forced exit.** Hold to the 15:30 ET flatten.
- **Entry window** is 09:35–11:00 ET, evaluated on the bar's *end* time.
- **Discipline**: one position at a time, global max 2 entries/day, and a
  lockout after any losing trade or failed setup. A stop-out is a failed setup
  even if a T1 trim left total PnL positive.
- **Universe** defaults to the original multi-asset list
  (QQQ, AMD, AAPL, SPY, TSLA, NVDA, GOOGL, AMZN, META, ORCL, MSFT) because
  `start_trader.bat` passes no args and the user explicitly restored that
  default. The spec-recommended focused run is `--symbols QQQ SPY`.
- **Fills**: a submitted order is not a filled order. Require `filled_qty > 0`;
  cancel any unfilled remainder and re-check once after cancel.
- **Restarts**: reconcile broker positions and rehydrate daily counters before
  accepting new signals. Seed history in `warmup=True` so restarts do not create
  retroactive trades. Stale bars may manage an open position but may not open a
  new one.

## Architecture map

- `run_live_trader.py` — daemon loop: market clock, polling, bar ingestion,
  warmup seeding, restart reconciliation, log/heartbeat.
- `src/execution/live_engine.py` — the state machine and all execution rules.
  Session-isolated indicators, 5m resampling, `_check_confirmation`,
  `_check_retest_and_entry`, `_manage_position`, `_exit_trade`,
  `reconcile_open_positions`.
- `src/execution/alpaca_executor.py` — contract selection and order execution.
  `_wait_for_fill` / `_cancel_remainder` are load-bearing.
- `src/execution/trade_logger.py` — trade journal. `initial_stop_price`,
  `setup_failed`, and initial-stop-anchored R-multiples matter.
- `src/strategy/premarket_retest.py` — backtest mirror. Keep its rules aligned
  with the live engine; if live changes, mirror it.
- `tests/test_execution_fixes.py` — regression suite for these rules, including
  end-to-end `on_new_bar` paths.

## Verification

```powershell
.venv\Scripts\python.exe -m pytest tests -q
.venv\Scripts\python.exe -m py_compile run_live_trader.py src/execution/live_engine.py src/execution/alpaca_executor.py src/execution/trade_logger.py src/strategy/premarket_retest.py
```

Expected: all tests pass (18 as of the execution-fixes commit).

Known pre-existing issue: running bare `pytest -q` from the repo root also
collects `test_optimized_portfolio.py`, which needs
`data/databento/QQQ_DBEQ.BASIC_60d_1m.csv` and fails if that file is absent.
Use `pytest tests -q` unless the data is present.

## Current work state

- Branch: `feature/execution-fixes`
- Commit: `2e85cc5 fix(live): enforce spec-compliant retest execution and risk rules`
- Default universe was restored to the original 11-symbol list at the user's
  request; use `--symbols QQQ SPY` for the spec-focused universe.
- `to_do.md` is deliberately left untracked (user's review document).
- The room-to-target filter is `MIN_ROOM_TO_TARGET_ATR = 0.5`. Decision:
  keep it. The oct-21 trades had $0.38–$0.98 of room and would not have been
  blocked; a shallow synthetic breakout was the only case it rejected. It now
  logs `WAITING for room:` once per setup instead of silently doing nothing.
- Next validation step: paper-trade one session with Alpaca to confirm fill
  polling, partial fills, and restart reconciliation in the real API.

## Working agreements / lessons

- Inspect code and logs before trusting a review; the review is a hypothesis.
- Fix logic, not just log text. If the operator cannot tell why the bot did not
  trade, add a one-time reason log.
- Keep execution state per symbol and per session; never let a multi-day buffer
  contaminate VWAP/EMA/ATR or the 5m resample.
- Prefer completed bars and explicit timestamps over "latest" lookups.
- When behavior changes, add a regression test that fails on the old behavior.
- Do not commit `to_do.md` or generated logs unless the user asks.
