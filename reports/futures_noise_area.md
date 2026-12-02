# Webull futures bot: research and backtest (Dec 1, 2026)

## Webull API: what it can do

Checked against the official Python SDK source (`webull-openapi-python-sdk` 3.1.2)
and developer.webull.com.

| Need | Webull OpenAPI | Notes |
|---|---|---|
| Futures order book | `get_futures_depth` | Level 2, 10 levels default, up to 50 for US futures |
| Trades / volume | `get_futures_tick` (aggressor `side`), `get_futures_footprint` (bid/ask volume per bar, 180 days), 1m bars (`volume`) | |
| Streaming | MQTT topics `quote` (book), `tick`, `snapshot` | max 3 pushes/s per connection, 5 connections |
| History | 1m bars 180 days, daily 5 years, max 1200 bars/call | `start_time`/`end_time` need SDK >= 3.1 |
| Futures orders | MARKET, LIMIT, STOP_LOSS, STOP_LOSS_LIMIT, TRAILING_STOP_LOSS | **no OCO/OTO/bracket for futures**, so the bot manages its own stop |
| Options | market data and trading supported | not used by this bot |
| Cost | paid OpenAPI market-data subscription (CME, or CME Group bundle) | separate from app subscriptions |

There is no historical order book, so order-book signals cannot be backtested from Webull.

## What the evidence says about volume / order-book strategies

* **Order-flow imbalance and queue imbalance** (Cont-Kukanov-Stoikov 2014;
  Gould-Bonart 2016; Kolm et al. 2023): they explain or predict only the next
  tick, or a few seconds ahead. An MNQ round trip costs about 4-5 ticks, so
  they cannot pay for it as a signal. **Used here for execution only.**
* **CVD divergence, absorption, volume-profile 80% rule, POC reversion**: no
  credible test after costs, only vendor numbers. Not used.
* **ORB with relative volume on NQ**: failed out of sample in a pre-registered
  replication. It also lost money in this repo's own replay. Not used.
* **Last-half-hour intraday momentum** (Gao et al. 2018; Baltussen et al. 2021):
  tested here on the QQQ proxy, 2020-2026.
  * Worked 2020-2022: net Sharpe 0.94.
  * **Reversed 2023-2026**: net Sharpe -1.47, t = -2.9.
  * Gold and oil lost money after costs.
  * Rejected.
* **Noise-area momentum** (Zarattini, Aziz & Barbon 2024): bands from the
  time-of-day noise, entries only at :00/:30, VWAP trailing exit. It lost
  money as an options strategy here because of spread costs. Futures costs
  are about 1/20 of that, and it holds up. **Adopted.**

## Backtest of the live code (`tools/backtest_futures.py`)

Data: QQQ 1m RTH bars, Jan 2020 - Nov 25 2026, scaled x41 into MNQ points (free proxy;
no data was purchased). Costs are 1 tick of slippage per side plus $0.62 fee
per side. Size is fixed at 1 MNQ, with the 1.5% disaster stop.

| Run | Sessions | Trades | Win % | Net | Max DD | Sharpe |
|---|---|---|---|---|---|---|
| Default 2020-2026 | 1735 | 1614 | 41.8% | **+$26,474** | -$3,163 | **1.25** |
| 2 ticks slippage | 1735 | 1614 | 41.6% | +$24,860 | -$3,344 | 1.17 |
| 2025-2026 only | 477 | 454 | 41.2% | +$10,110 | -$3,163 | 1.18 |

Every year was positive: 2020 +$1.5k, 2021 +$2.3k, 2022 +$4.4k, 2023 +$4.2k,
2024 +$4.0k, 2025 +$4.3k, 2026 YTD +$5.8k.

Every robustness variant stayed positive, with Sharpe between 0.92 and 1.30:
3 ticks of slippage, lookback 10 or 20, checks every 15 minutes, no disaster
stop, a 0.8% disaster stop. Win rate is about 42%. The edge comes from letting
trend days run (EOD exits), so expect many small losses.

The live engine and the paper broker replayed the last 6 sessions and matched
the backtest trade for trade.

## Live data setup: free

The Webull account's OpenAPI permissions (Dec 1 2026):
- Nasdaq Basic Non-Display: **free** until 08/04/2027.
- CME Non-Display: $228/month.
- Nasdaq TotalView: $135/month.
- OPRA: $4.99/month.

The bot therefore reads **QQQ** 1m bars for its signals, which is exactly the
data the backtest used, and trades **MNQ** with market orders. No paid data
is needed. An end-to-end replay of the last 6 sessions in this setup matched
the backtest trade for trade.

Nasdaq Basic only shows Nasdaq-venue trades. As a proxy for a partial feed,
the backtest on the free IEX QQQ feed (Dec 2025 - Nov 2026) matched 212 of
~235 full-feed trades: +$6.2k vs +$5.5k, Sharpe 1.40 vs 1.22.

## Caveats

* QQQ is a proxy. MNQ also trades overnight and its prices differ slightly
  from QQQ x41. The strategy uses only 09:30-16:00 bars, so the mapping is
  close, but it is not real MNQ data.
* In the free setup MNQ is traded with market orders and no book check.
  The backtest charges 1 tick of slippage per side; MNQ's RTH liquidity
  normally fills a 1-lot within that. The order-book layer only runs with
  `--signal none` and paid CME data.
* Zarattini et al.'s SPY version decayed in an independent 2025-26
  replication. This NQ proxy did not, but monitor live results against the
  backtest before scaling.
* Gold (MGC) and oil (MCL) were **not** validated. On Yahoo 60m bars, gold was
  flat after costs and oil lost money. The bot refuses them unless you pass
  `--allow-unvalidated`.

## Sources

* Webull: https://developer.webull.com/apis/docs/reference/futures-market-data/ ,
  https://developer.webull.com/apis/docs/trade-api/futures/ ,
  https://github.com/webull-inc/webull-openapi-python-sdk
* Zarattini, Aziz, Barbon (2024) Beat the Market: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4824172
* Baltussen, Da, Lammers, Martens (2021) Hedging demand and market intraday momentum: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=3760365
* Gao, Han, Li, Zhou (2018) Market intraday momentum (JFE)
* Cont, Kukanov, Stoikov (2014): https://arxiv.org/abs/1011.6402 ; Gould & Bonart (2016): https://arxiv.org/abs/1512.03492
* NQ ORB out-of-sample failure: https://www.quantconnect.com/forum/discussion/21814/
