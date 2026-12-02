# Auto_Trader (branch `feature/webull-futures-orderflow`) — Project Memory

This branch is a **Webull-only futures bot**. The Alpaca options bot, the
premarket-retest strategy and the IBS trader were removed here on Dec 1, 2026.
They still exist on `feature/profitability-fixes` and `main`. Do not
reintroduce Alpaca or the old strategies on this branch.

## Mission

Trade CME micro futures through the Webull OpenAPI with **noise-area intraday
momentum** (Zarattini, Aziz & Barbon 2024). Keep live behavior identical to
the backtested code. Full research and results:
`reports/futures_noise_area.md`.

## Data setup (decided by the user, Dec 1 2026)

- **Default, free:** signals come from **QQQ** 1m bars through Webull's
  OpenAPI. The account's "Nasdaq Basic Non-Display" OpenAPI permission is
  free until 08/04/2027. **MNQ** is traded with **MARKET** orders, which need
  no data subscription. This matches the backtest exactly: the backtest runs
  on QQQ bars.
- Webull "CME Non-Display" OpenAPI data costs $228/month. The user declined
  it because it would eat about half the expected profit on 1 MNQ. The
  account's free "CME Group Futures Level 2" is Terminal/app-only and does
  **not** cover the API.
- `--signal none` switches to MNQ's own bars plus order-book entries. This
  requires the paid CME data. Keep that path working but not default.
- QQQ vs MNQ: same index and the same % moves intraday. Price ratio is ~41
  (`--signal-ratio`, used only for sizing and dry-run fills). Strategy prices
  (bands, disaster check, `signal_entry`) are QQQ units. Fills, the broker
  stop and P&L are MNQ units from real fills.
- Feed check: on Dec 2025 - Nov 2026, full-SIP QQQ vs free IEX QQQ gave 212
  identical trades out of ~235 and a similar result (+$5.5k vs +$6.2k).
  Nasdaq Basic is also a partial feed; expect similar small differences.

## Strategy rules (src/futures/noise_area.py, shared by live and backtest)

- Session 09:30-16:00 ET for MNQ (13:00 on early-close days). Bars are 1m,
  stamped at bar start.
- `sigma[m]` is the mean over the prior 14 sessions of `|close(m)/open - 1|`.
  A minute needs at least 12 samples.
- `UB = max(open, prev_close)*(1+sigma)` and `LB = min(open, prev_close)*(1-sigma)`.
- Decisions only on bars ending at :00/:30, first at 10:00.
  Long if close > UB, short if close < LB.
- Trailing exit at a check: long when close < max(UB, VWAP), short when
  close > min(LB, VWAP). A position may reverse on the same check.
- Flatten on the bar ending 1 minute before the close.
- Disaster stop 1.5% from entry. It rests at the broker as a STOP_LOSS order
  and is also checked on bar high/low.
- Sizing defaults to `fixed`: `--max-contracts` (default 1), reduced until
  notional ≤ 4× equity. `voltarget` (2% daily vol) is opt-in. At ~2.4% daily
  vol it sizes $50k equity to 0 MNQ.

## Execution invariants (src/futures/engine.py, orderbook.py)

- A submitted order is not a fill. Poll the order, cancel any remainder, and
  re-check once after the cancel.
- Free mode: entries and exits are MARKET orders and the futures book is
  never read. The broker stop is placed at the MNQ fill × (1 ∓ 1.5%). With
  no fill price there is no broker stop, and the bar-close disaster check on
  QQQ still applies.
- The rules below for the gate, passive entries and marketable limits apply
  only to `--signal none` (book mode).
- Entry liquidity gate: spread ≤ 2 ticks, opposing top-5 depth ≥ 3× qty.
  Wait up to 20s, then skip.
- Entry: post at our touch when top-of-book imbalance favors us by ≥ 0.3,
  for up to 15s. Otherwise, or for the remainder, send a marketable limit at
  the touch ± 2 ticks.
- Exits are never gated: marketable limit first, then MARKET. Cancel the
  resting stop before exiting. A failed exit retries every poll and the day
  is not marked done until flat.
- Webull has no OCO/bracket orders for futures, so the bot owns the
  stop-order lifecycle.
- Stale bars (> 90s late) may exit but not enter. A warmup replay on restart
  never trades. On restart the bot adopts the broker position and rests a
  stop for it.
- Daily loss limit: 3% of start-of-day equity blocks new entries.
- One position at a time. `logs/futures_trader.lock` stops a second daemon.
- MGC/MCL are refused unless `--allow-unvalidated`; they failed the backtest.

## Architecture

- `run_futures_trader.py`: daemon, `--probe`, `--version`. **Paper is the
  default; real orders need `--live`** (`--dry-run`/`--paper` are accepted
  but redundant). Writes a STARTUP line, heartbeats every 5 min with
  `state=ACTIVE|IDLE next=...`, and logs to `logs/futures_trader.log`.
  Always-on: it runs until Ctrl+C, the window closes, or `logs/STOP` appears
  (`stop_trader.bat`). It makes **no Webull calls while idle**: weekends, NYSE
  holidays (`instruments.market_holidays`), before 09:10 ET (prepares 20 min
  before the open), and after the day is done. An open trade or a pending
  exit keeps it active. Webull login is retried with backoff. It keeps
  Windows from sleeping (`SetThreadExecutionState`). Exit codes: 0 stopped,
  2 config error, 3 already running; the launcher restarts on anything else.
- `start_futures_trader.bat`: runs the bot in the current window, restarts
  it 30 s after a crash, and shows a 10 s warning before `--live`.
- Paper account: `logs/paper_account.json` (start balance, balance, fees,
  open position). It survives restarts. A new account starts at $25,000
  (`--paper-equity`); `--paper-reset` starts over. Fills are QQQ×41 ± 1 tick,
  with `--fee-per-side` (default $0.62). Journal rows carry `mode`
  (PAPER/LIVE), `gross_usd`, `fees_usd` and `pnl_usd` (net of the
  estimated fees, like the backtest).
- `src/futures/instruments.py`: specs, front-month roll (MNQ rolls 8 days
  before the third-Friday expiry), early closes.
- `src/futures/noise_area.py`: strategy, context, sizing.
- `src/futures/orderbook.py`: book metrics, liquidity gate, entry plan.
- `src/futures/broker.py`: `WebullBroker` (SDK ≥ 3.1.2), `StockBars` (QQQ
  1m bars, one 09:30-16:00 request per weekday, US_STOCK/US_ETF category
  auto-detect), defensive payload parsers, `PaperBroker` (estimated MNQ
  market fills from QQQ × ratio in free mode).
- `src/futures/engine.py`: daily state machine, execution, journal
  `logs/futures_trades.jsonl`, state `logs/futures_state.json`.
- `check_status.py` / `check_status.bat`: read-only terminal dashboard for
  a second window (refreshes every 15 s; `--every N`, `--once`; the .bat
  restarts it after a crash, and a bad refresh is shown and retried). Shows
  daemon status (lock), mode/code/heartbeat, SLEEPING vs WATCHING, the paper
  account, today's position and realized P&L, next decision time, stats for
  the current mode's trades vs the backtest, last trades, recent events and
  errors. It makes no Webull API calls, so it cannot show open P&L.
- `tools/backtest_futures.py`: runs the live strategy code on 1m CSVs
  (default is the QQQ proxy ×41).
- `tools/futures_research.py`: research comparisons (last-half-hour
  momentum, noise area, gold/oil).

## Verification

```powershell
.venv\Scripts\python.exe -m pytest tests -q
.venv\Scripts\python.exe -m py_compile run_futures_trader.py src\futures\broker.py src\futures\engine.py src\futures\instruments.py src\futures\noise_area.py src\futures\orderbook.py
.venv\Scripts\python.exe tools\backtest_futures.py
```

Expected: 34 tests pass. The backtest shows 1614 trades, about +$26.5k net,
max DD about -$3.2k, Sharpe about 1.25 (1 MNQ, Jan 2020 - Nov 2026).

The project `.venv` holds SDK 3.1.2. The global Python has 2.0.2 (used by the
Webull MCP server), and 2.0.2 cannot fetch bars by time range.

## Open items before live money

1. Webull credentials go in `.env` (`WEBULL_APP_KEY`, `WEBULL_APP_SECRET`,
   `WEBULL_ACCOUNT_ID`). The account must be futures-enabled and the CME
   OpenAPI market-data subscription active.
2. Run `--probe`. Confirm that QQQ bars come back (and under which
   category), the contract symbol format (`MNQZ6`), the bar `time` stamping
   (`WEBULL_BAR_TIME=start|end`), and the position/balance field names.
   Futures data errors are expected without CME data. Also check whether
   Webull's historical QQQ bars are Nasdaq-only or consolidated. The parsers
   follow Webull's MCP formatters but are unverified against a live account.
   **Verified Dec 1 2026 (first probe):** QQQ bars come back under `US_STOCK`
   with `delay_minutes: 0`. `time` is UTC and marks the bar **start** (the last
   RTH bar is 20:59Z = 15:59 ET), so `WEBULL_BAR_TIME=start` is correct.
   Prices and volumes match Yahoo's consolidated 1m bars (e.g. 15:55 vol
   273,824 vs 273,849), so the history is consolidated, not Nasdaq-only.
   `parse_bars` handles the nested `result[].result[]` payload. The futures
   account is the one with `account_class: FUTURES`. Contracts list `MNQZ6`
   (expires 2026-12-18, matches `approx_expiry`; the bot rolls to MNQH7 on
   Dec 11). Balance has `total_net_liquidation_value`, which `parse_equity`
   reads. Futures bars/depth/ticks return 403 `MARKET_DATA_NOT_SUBSCRIBED`, as
   expected. Still unverified until the first position or order exists: the
   position and order-detail field names.
   The futures account showed $0.00 on Dec 1. At ~$55k MNQ notional the 4×
   cap needs about $14k equity for 1 contract; with less, sizing gives 0 and
   live mode never trades.
3. Paper-trade (`start_futures_trader.bat`, the default) for at least one session and compare the journal with
   `tools/backtest_futures.py` on the same days.
4. Webull's test environment (`WEBULL_ENVIRONMENT=uat`) may not support
   futures orders. There is no documented futures paper trading.

## Working agreements

- Inspect code and logs before trusting a review.
- When behavior changes, add a regression test that fails on the old behavior.
- After changing code, restart the daemon and check the STARTUP line's commit.
- Do not commit logs or `data/`.
