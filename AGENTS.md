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
  Never on the wrong side. This is the thesis stop.
- **Real risk unit (1R)** is `max(0.5 × ATR, |entry − thesis_stop| + 0.25,
  0.20)`. A separate hard stop sits at `entry ± 1R` and is active only before
  T1. It caps gap/spread/stop-overshoot losses without replacing the thesis
  stop or the 5-minute-close stop.
- **Sizing** is `qty = floor(risk_budget / (1R × 100 × delta))`, capped by
  `max_contracts`. If even one contract exceeds the budget, skip the trade.
  `risk_budget=0` preserves the legacy fixed-contract mode for tests.
- **Pre-T1 stop trigger** is the first completed 5-minute close through the
  stop. Wicks do not stop the trade out.
- **Blow-through backup**: an intrabar breach deeper than `0.5 × ATR` beyond the
  stop exits immediately (gap protection).
- **T1** trims the configured fraction (default 1/3) on the first bar extreme
  that prints the session HOD/LOD, not on a close. Stop then moves to
  breakeven. The setup is skipped if T1 is closer than `1.5R` from entry.
- **Continuation (trend-day fallback)**: after a 5m confirmation close beyond
  PMH/PML, if the next completed 5m bar does *not* touch the retest level and
  closes beyond the confirmation candle's high (long) / low (short) within
  `1.0 × ATR`, enter at that 5m close as `TYPE_C`. The stop is the tighter of
  the confirmation candle low/high ± `$0.05` and a `1.0 × ATR` volatility
  stop; the same 1R formula, hard stop, and pre-T1 5m-close stop apply. T1 is
  HOD/LOD + `0.5 × premarket range`, floored at `1.5R`; T2 is T1 + `0.5 ×
  premarket range`, clamped `2R–3R`. Extension expiry waits for the first
  completed 5m bar after confirmation so a fast trend cannot expire the setup
  before the continuation close is evaluated. The live launcher defaults it
  ON; the engine default is OFF for tests; `--no-continuation` disables it and
  `--max-continuation-entry-atr` / `--continuation-stop-atr` expose the
  thresholds.
- **Runner** trails the prior completed 5-minute low (long) / high (short),
  never below/above breakeven. The 9-EMA assist is no longer mixed into the
  primary trail.
- **T2** closes the runner at the HOD/LOD plus `0.5 × premarket range`
  (the "1.5× range extension" from the level), clamped into a `2R–3R` band.
- **T2 trailing take-profit** (live launcher and backtest ON; engine default
  OFF for unit tests): when the bar that first prints T2 also closes at or
  beyond T2 (plus an optional `t2_trail_momentum_atr` buffer), do not exit at
  T2. Raise the stop to at least T2 and trail the best print since T2 by
  `t2_trail_atr` ATR (default 0.5). Exit `T2_TRAIL_STOP` on the first
  1-minute close back through the trail. A wick-only T2 print still exits at
  `T2_TARGET_HIT`, and the one-contract case (no T1 trim) also trails.
  `--no-t2-trail`, `--t2-trail-atr`, and `--t2-trail-momentum-atr` expose it.
- **No 30-minute forced exit.** Hold to the 15:30 ET flatten.
- **Entry window** is 09:45–11:00 ET in the live daemon (09:35 remains the
  engine default for tests), evaluated on the bar's *end* time.
- **Discipline**: one position at a time, global max 2 entries/day, and a
  lockout after any losing trade or failed setup. A stop-out is a failed setup
  even if a T1 trim left total PnL positive.
- **Universe** defaults to the original multi-asset list
  (QQQ, AMD, AAPL, SPY, TSLA, NVDA, GOOGL, AMZN, META, ORCL, MSFT) because
  `start_trader.bat` passes no args and the user explicitly restored that
  default. The spec-recommended focused run is `--symbols QQQ SPY`.
- **Fills**: a submitted order is not a filled order. Require `filled_qty > 0`;
  cancel any unfilled remainder and re-check once after cancel. Buys are
  marketable limit orders at the ask, sells at the bid, with one more
  aggressive retry; market orders only when no quote exists. Reject contracts
  outside the spread/OI caps instead of paying an unbounded spread.
- **ATR**: seed from the prior session's completed 5-minute bars at startup
  **and at each daily reset** so the opening candle cannot act as a fake
  ATR(14), and a long-running daemon does not keep a days-old seed. Cap ATR at
  3% of price. VWAP/EMA stay strictly current-session.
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

Expected: all tests pass (56 as of the Nov 26 profitability review).

Known pre-existing issue: running bare `pytest -q` from the repo root also
collects `test_optimized_portfolio.py`, which needs
`data/databento/QQQ_DBEQ.BASIC_60d_1m.csv` and fails if that file is absent.
Use `pytest tests -q` unless the data is present.

## Current work state

- Branch: `feature/profitability-fixes`
- Latest execution/status commit:
  `a2e3052 feat(engine): trail T2 when momentum continues`
- The Nov 2-3 zero-trade run exposed a stale-ATR bug: the daemon had seeded
  `atr_history` from Oct 29 at startup and never refreshed it at a daily reset.
  That collapsed the `1.2 × ATR` extension/room/retest thresholds, so 29 armed
  setups expired almost immediately (26 on extension) and none reached entry.
  `_start_new_day()` now reseeds ATR from the immediately prior session's RTH
  5-minute true ranges in `bars_1m`.
- Relative volume now uses a post-open baseline: once three 5-minute bars after
  10:00 ET exist, the opening 30-minute volume spike is excluded from the
  20-bar average. A normal 10:30 confirmation was previously reading 0.2-0.5x
  against the open and being skipped by the `1.0x` gate.
- `MAX_EXTENSION_ATR` is 1.5 (from 1.2). This is an expiry/opportunity
  calibration, not a change to the entry trigger: the 5-minute close, wick
  retest, 0.5-ATR no-chase entry distance, 60-minute expiry, thesis/hard stop,
  T1/T2, and sizing rules are unchanged. On the Nov 2-3 replay, 1.5 produced a
  valid NVDA retest entry where 1.2 produced none.
- The Nov 4-5 zero-trade run exposed a second expiry bug: the extension clock
  was anchored to the premarket level. Most confirmations closed several ATR
  beyond the level, so 80 of 81 armed setups expired on the next bar before a
  retest was possible (QQQ Nov 4: level `$690.77`, 5m close `$697.43`; AAPL:
  `$342.63` vs `$350.41`). The clock now starts at the confirmation close;
  entry still requires a wick touch of the level and the 0.5-ATR no-chase check.
  On the Nov 4-5 replay this produced one AMZN retest entry; Nov 5 was a trend
  day with no valid retest. Lowering relative volume to `0.8` added no entries,
  so the `1.0x` gate stays.
- Stale `ARMED_A`/`ARMED_B` states are cleared with a log line once the 11:00 ET
  entrance window closes, so the monitor cannot show an armed setup that can no
  longer trade.
- Nov 6 was not a setup-detection failure: the engine armed 10 setups, but none
  produced a valid retest. QQQ and AAPL wicked too far through their levels
  (penetration `$2.87` and `$0.95`, well over the cap), while TSLA, AMZN, and
  ORCL pulled back only to within `0.18-0.34 ATR` of the level and never
  touched. SPY/AMD had weak retests. Disabling the index trend, removing the
  room gate, and lowering relative volume to `0.8` all still produced zero
  entries on replay; a `0.15 ATR` touch band added one SPY entry that hit the
  hard stop. The strict retest rules stayed.
- A retest that penetrates the level deeper than the cap now voids the setup
  immediately with `RETEST FAILED: penetration ...`, matching R3. Previously it
  stayed armed silently until the 60-minute timeout. The index-trend check now
  runs only after a valid retest exists, so `ENTRY SKIPPED: trend` no longer
  appears on bars that never touched the level.
- Nov 9 was another trend day: 19 setups armed, 16 room waits, 5 failed retests,
  9 extension expiries, 1 time expiry, **0 entries**. Price never retested PMH,
  VWAP, the opening range, or the 1m/5m EMA9. The user chose "retest a nearer
  level", so near-retest mode was added: when the confirmation close is at
  least `1.5 × ATR` beyond the premarket level, select the nearest support
  between that level and the close from VWAP, 1m EMA9, 5m EMA9, and ORH (long)
  / ORL (short). It keeps the same wick-touch, penetration cap, close-back,
  quality, thesis stop `level ± 0.05`, hard stop, T1/T2, and sizing rules. The
  live launcher defaults it ON; `--no-near-retest` disables it and
  `--near-retest-trigger-atr` changes the trigger. The engine default stays OFF
  for unit tests.
- Near-retest backtest, Nov 2-9 on QQQ/SPY/AMD/TSLA/AAPL/AMZN: strict mode made
  **1 entry** (Nov 2 QQQ hard-stop loss, `-0.99R`); near mode made the **same
  1 entry**. It added armed setups on Nov 6 and Nov 9 but no fills. On Nov 9 the
  post-09:45 low never reached even the 1m EMA9 (QQQ low `$670.00` vs near level
  `$668.39`; SPY `$745.88` vs `$745.31`), so nearer-level retests alone still
  produce zero trades on this kind of trend day.
- Remaining trend-day blocker: when the entry is near the session high, T1
  (the session HOD/LOD) is too close for `min_t1_r` and the room gate. A nearer
  retest fixes the level, not the target. The user chose "add continuation
  entry + farther targets" on Nov 9, so `TYPE_C` was added. It requires a
  completed 5m close beyond the confirmation candle high/low, does not require
  a retest of the level, and only fires within `1.0 × ATR` of the signal bar.
  The stop is the tighter of the signal candle low/high ± `$0.05` and a
  `1.0 × ATR` volatility stop. T1 is HOD/LOD + `0.5 × premarket range`, floored
  at `1.5R`; T2 is T1 + `0.5 × premarket range`, clamped `2R–3R`. Extension
  expiry is deferred until the first completed 5m bar after confirmation so the
  setup cannot die on an intermediate 1m bar before continuation is checked.
- Continuation backtest, Nov 2-9 on QQQ/SPY/AMD/TSLA/AAPL/AMZN: **6 entries,
  4 wins, 2 losses, +$632, +4.40R** (Nov 2 AMZN +2.01R; Nov 4 QQQ `-1.0R`;
  Nov 5 QQQ +2.0R and AMZN +0.94R; Nov 6 SPY `-1.0R`; Nov 9 QQQ +1.45R). The
  near-only baseline was 2 entries, 1 win, 1 loss, +$48, +1.34R; strict was
  1 entry, 0 wins, 1 loss, -$162, -0.99R. A `0.5 × ATR` continuation stop was
  too tight (four hard stops), so the default is `1.0 × ATR`. This is a
  six-session sample, not proof of an edge.
- Nov 9 continuation replay: QQQ entered at `$671.92` with stop `$671.14`,
  hard stop `$670.89`, T1 `$673.46`, T2 `$674.63`; T1 hit and the runner
  exited near breakeven as a small win. SPY did not take the continuation
  because its 5m bar touched the near retest level, so the retest path kept
  priority.
- Test suite is 50 passing tests after the ATR, relative-volume, extension,
  entry-window, deep-penetration, trend-log-order, near-retest, continuation,
  and T2-trailing regression tests; `py_compile` is clean.
- Every daemon start writes a `STARTUP code=<git> ...` line to
  `logs/live_trader.log` with the checked-out commit and the active risk,
  target, filter, and option-cost settings. After any deploy, confirm that line
  before trusting the run.
- `python run_live_trader.py` now works under the plain global interpreter:
  it loads the project-root `.env`, imports backtrader-backed feeds lazily, and
  writes ET log timestamps. `--version` prints the checked-out commit. A second
  daemon still refuses to start and now prints the running daemon's STARTUP
  line so it is obvious which code is already active.
- `python check_status.py` defaults to a 15-second refresh, uses the project
  root's account/journal, and shows the daemon's running code beside the
  workspace code. It reads the latest heartbeat only after the most recent
  STARTUP line, so a previous process's heartbeat is not shown as live.
- `run_live_trader.py` holds `logs/trader.lock` for the life of the process; a
  second daemon exits instead of submitting duplicate orders. The OS releases
  the lock on crash or force-kill.
- A long-running daemon does not reload code. The Oct 28 live process had been
  started on Oct 23 and therefore never loaded the profitability package from
  `8d1f185`; the restart at 12:19 ET is the first run of the new rules.
- The live launcher (`run_live_trader.py`) opts into the profitability package:
  `risk_budget=200`, `max_contracts=3`, `entry_start=09:45`, `min_t1_r=1.5`,
  trim `1/3`, T2 `2R-3R`, relative volume `1.0x`, extreme-gap cap `3.0%`,
  rejection candle on, index trend on, near-retest on (`1.5 × ATR` trigger),
  continuation on (`1.0 × ATR` max chase, `1.0 × ATR` stop), T2 trailing
  take-profit on (`0.5 × ATR` trail, `0.0 × ATR` momentum buffer),
  option spread caps `$0.15` / `0.75%`, min OI `100`. All are CLI flags;
  engine defaults keep the older behavior for unit tests.
- Opportunity filters and execution rules are deliberately separate. The gap
  and relative-volume gates were loosened because they were blocking normal
  sessions; `--max-gap-pct` and `--min-rel-volume` expose them. The 5-minute
  confirmation, wick retest, thesis/hard stop, T1/T2, runner trail, sizing, and
  loss-lockout rules remain strict.
- Default universe remains the original 11-symbol list at the user's request;
  use `--symbols QQQ SPY` for the spec-focused universe.
- `to_do.md` is deliberately left untracked (user's review document).
- The room-to-target filter is `MIN_ROOM_TO_TARGET_ATR = 0.5`. Decision:
  keep it. The oct-21 trades had $0.38–$0.98 of room and would not have been
  blocked; a shallow synthetic breakout was the only case it rejected. It now
  logs `WAITING for room:` once per setup instead of silently doing nothing.
- Nov 17 QQQ was a `TYPE_C` short: entry `$654.95`, T1 `$651.56`, T2
  `$650.43`. T1 hit with one contract open, so no trim was possible; T2 hit
  and the runner closed at `$650.43` while the underlying kept falling (MFE
  `5.09` points). This trade motivated the T2 trailing take-profit. Unit tests
  cover the long, short, one-contract, wick-only-T2, and flag-off paths. The
  daemon started Nov 11 is still running the old code; the new behavior does
  not go live until the next approved restart.
- Next validation step: paper-trade one session with `--symbols QQQ SPY` to
  measure fill quality, partial fills, spread/OI filter behavior, restart
  reconciliation, and realized R-multiples. The 10-trade sample was too small
  to prove an edge; the code now removes the old loss mechanics, but
  profitability still needs live paper evidence.

## Nov 26 profitability review (replay of the live engine)

- `tools/download_history.py` pulls ~1 year of 1m SIP bars (04:00-16:00 ET) to
  `data/history/` (git-ignored). `tools/replay_backtest.py` replays them through
  the real `LiveTradingEngine` (dry-run, all symbols interleaved, live launcher
  config as `LIVE_PRESET`) and re-prices every fill with
  `tools/option_model.py` (Black-Scholes on the 1.5%-ITM next-day contract,
  buy at ask / sell at bid within the executor's $0.15 / 0.75% caps, fees).
  `--set key=value` overrides engine kwargs; UPPER_CASE keys patch module
  constants. `tools/research_strategies.py` tests published strategies
  (noise-area momentum, 5m ORB) with the same cost model and an in/out split.
- Live config, QQQ+SPY, 2025-11-05..2026-11-25 (266 sessions): 110 trades,
  37% win, net about $0 after costs (+$2.7k before spread/fees), max DD -$3.6k.
  108/110 entries are `TYPE_C` continuation; the PM retest fired twice a
  year. 60/110 trades hit the hard 1R stop; 52% of those had first been
  +0.5R and 28% +1R. Holding every entry to 15:30 averaged +0.56R vs +0.15R
  realized. Every variant (trend filter, trim/T1, stops, sizing, rel-volume)
  loses Nov-May and wins Jun-Nov: the result is regime-driven, not an edge.
- Published strategies after option costs on the same year: noise-area
  momentum -$3.3k (+$3.0k frictionless), 5m ORB -$6.2k. Not adopted.
- Fixes (default behavior): T2 is always beyond T1 (the 2-3R clamp put T2
  inside a far continuation T1); blow-through exit is pre-T1 only (it used to
  close profitable runners as BLOWTHROUGH_STOP and trigger the loss lockout);
  short setups now defer extension expiry to the next 5m bar like longs.
- New opt-in `breakeven_at_r` / `--breakeven-at-r` (default 0 = off): pre-T1
  stop to entry after +N R, 1m-close exit `BREAKEVEN_STOP`. At 1.0R the
  year replay was +$277 with max DD -$2.6k (vs -$3.6k); 0.75R was worse.
- Sizing note: `risk_budget=200` buys one contract on ~70% of trades, so the
  T1 trim never happens on them.

## Nov 26 rebuild: IBS mean-reversion trader (new primary strategy)

- Research + tests showed the options retest bot, ORB and noise-area momentum
  have no edge after costs; daily IBS mean reversion on QQQ does. Full report:
  `reports/ibs_backtest.md`.
- Strategy logic: `src/strategy/ibs_reversion.py` (pure, unit-tested). Live
  daemon: `run_ibs_trader.py` / `start_ibs_trader.bat` (paper by default,
  decides 2 min before the close incl. early closes, IEX data, broker
  positions are truth, state in `logs/ibs_state.json`, lock
  `logs/ibs_trader.lock`, 35% drawdown kill-switch, `--dry-run`, `--once`).
  Defaults: QQQ signal -> TQQQ, 67% gross, entry IBS<0.10, exit IBS>0.80 or
  close > prior high.
- Backtest with the live decision code: `tools/backtest_ibs.py` (1m bars in
  `data/history_long`, decision at 15:58). Default config Feb 2020-Nov 2026:
  CAGR 38.7%, Sharpe 1.33, max DD -21.6%, ~24 trades/yr, 72% win.
- Daily research lab: `tools/daily_lab.py` (10y daily bars in `data/daily`).
- Live-data gotcha: Alpaca stamps today's daily bar at 00:00 ET, so a daily
  request ending 09:30 still returns today; filter by date (fixed + verified).
- The old options daemon (`run_live_trader.py`) is unchanged and still
  available; do not run both on the same account without deciding capital split.

## Working agreements / lessons

- Inspect code and logs before trusting a review; the review is a hypothesis.
- Fix logic, not just log text. If the operator cannot tell why the bot did not
  trade, add a one-time reason log.
- Keep execution state per symbol and per session; never let a multi-day buffer
  contaminate VWAP/EMA or the 5m resample. ATR is the one deliberate exception:
  it is seeded from the prior session's completed 5m bars and then updated only
  with current-session bars.
- Prefer completed bars and explicit timestamps over "latest" lookups.
- When behavior changes, add a regression test that fails on the old behavior.
- After changing execution code, restart the daemon and verify the `STARTUP`
  line's commit hash and config. Editing files does not update a running Python
  process.
- Do not commit `to_do.md` or generated logs unless the user asks.
