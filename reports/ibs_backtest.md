# IBS Mean-Reversion Strategy — Research & Backtest Report (Nov 26, 2026)

## Why the bot was rebuilt

| Test (after realistic option costs) | Period | Result |
|---|---|---|
| Old premarket-retest options bot, live config (`tools/replay_backtest.py`) | Nov 2025 – Nov 2026, QQQ+SPY | 110 trades, 37% win, **≈ $0 net** (+$2.7k before spread/fees), max DD −$3.6k |
| Zarattini "noise area" intraday momentum | same | **−$3.3k** (+$3.0k before costs) |
| 5-minute opening-range breakout | same | **−$6.2k** |
| Crypto Donchian trend ensemble (BTC/ETH, Alpaca data) | 2021 – 2026 | Sharpe ~0.4 |

Two independent research passes (papers + post-publication replications) found
that the only family with an edge that **survived after publication and after
costs** is daily mean reversion on index ETFs — the Internal Bar Strength
(IBS) effect (Pagonidis 2013; QQQ replications: post-2014 Sharpe ~1.1 vs ~0.9
buy-and-hold). Calendar effects, pre-FOMC drift, overnight-only holding,
intraday momentum and RSI(2) on single stocks have decayed.

## Rules (`src/strategy/ibs_reversion.py`)

* IBS = (close − low) / (high − low) of the current session.
* At **2 minutes before the close**: buy if QQQ's IBS < 0.10.
* Exit at the close when IBS > 0.80 or the close is above the prior day's high.
* Vehicle: **TQQQ** (3x) with **67% of equity** (default), or QQQ shares (1x).
* Shares/ETFs, not options: the average trade (+0.9% on QQQ) would be eaten by
  option spreads. No day trades, so the PDT rule does not apply.

## Results — realistic backtest (`tools/backtest_ibs.py`)

Decision made from 1-minute bars at 15:58 (the bot never sees the final bar),
fill at the close, 3 bps (1x) / 5 bps (3x) per side. Feb 2020 – Nov 25 2026.

| Config | CAGR | Sharpe | Max DD | Trades/yr | Win % | 2023–26 CAGR / DD |
|---|---|---|---|---|---|---|
| QQQ 1x, 100% | 20.3% | 1.37 | −11.1% | 23.5 | 73.8 | 13.9% / −11.1% |
| **QQQ → TQQQ, 67% (default)** | **38.7%** | **1.33** | **−21.6%** | 23.5 | 71.9 | **24.6% / −21.6%** |
| QQQ → TQQQ, 100% | 60.3% | 1.34 | −31.3% | 23.5 | 71.9 | 37.8% / −31.3% |
| QQQ+IWM 1x | 15.8% | 1.06 | −15.6% | 45.8 | 69.1 | 10.7% / −15.6% |
| QQQ+IWM → TQQQ/TNA, 100% | 39.8% | 0.99 | −42.2% | 45.8 | 66.6 | 26.1% / −42.2% |

Default config by year: 2020 +152%, 2021 +24%, 2022 +26%, 2023 +54%,
2024 +25%, 2025 +17%, 2026 YTD +4%.

Longer daily-bar check (2016 – 2026, final-bar signals, QQQ 1x IBS<0.1):
CAGR 16.4%, Sharpe 1.29, max DD −13%; 2016–21 Sharpe 1.35, 2022–26 Sharpe 1.24.

## Robustness checks

* **Decision time** 15:50 / 15:55 / 15:58 → QQQ 1x CAGR 17.5% / 15.8% / 20.3%:
  noise of a few points; edge persists at every cutoff.
* **IEX vs SIP data** (live bot uses free IEX): entry-signal agreement 99.2%;
  2024–26 backtest on IEX data 21.6% CAGR vs 18.6% on SIP, same −21.6% DD.
* **Thresholds** 0.10–0.30 all profitable; 0.10 is the most stable in/out of sample.
* Adding more ETFs (17-ETF basket) increased trades but failed out of sample.

## Honest caveats

* 2020 (COVID volatility) was an outlier year; 2023–26 is the better guide.
* 2026 has been weak (+4% YTD): the edge is lumpy and works best in
  volatile, choppy markets; it lags buy-and-hold in smooth bull runs.
* TQQQ can lose ~17% on one trade (worst trade); a −30% to −40% drawdown is
  possible even though the backtest worst was −21.6% at 67%.
* Backtests fill at the official close; live market orders at 15:58 will
  differ by a few cents. Paper-trade before funding.
