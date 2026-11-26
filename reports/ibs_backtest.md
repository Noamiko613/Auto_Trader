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

## Option B: trading the IBS signal with QQQ options (`tools/backtest_ibs_options.py`)

Same 15:58 signals; Black-Scholes priced with that day's VXN (QQQ implied vol)
plus put skew; half the bid/ask (0.6% of mid, $0.05-$0.40) paid on every leg
and side; whole contracts from a $9,119 account; premium per trade = 30% of
equity. Feb 2020 - Nov 2026, 160 trades.

| Structure | CAGR | Max DD | Win % | Worst trade (premium) | 2026 YTD |
|---|---|---|---|---|---|
| 7 DTE, 0.70 delta call | 50.0% | -62% | 65 | -100% | -50% |
| 14 DTE, 0.70 delta call | 42.4% | -45% | 68 | -100% | -40% |
| 14 DTE, 0.85 delta call | 43.4%* | -26% | 71 | -63% | -17% |
| 30 DTE, 0.70 delta call | 35.6% | -27% | 69 | -65% | -19% |
| 30 DTE, 0.85 delta call | 27.6% | -17% | 71 | -45% | -12% |
| 60 DTE, 0.70 delta call | 23.2% | -19% | 69 | -44% | -14% |
| 30 DTE 0.70/0.35 call spread | 24.1% | -22% | 71 | -52% | -7% |
| *TQQQ shares, 67% (comparison)* | *38.7%* | *-21.6%* | *72* | *-17% (position)* | *+4%* |

Validation against real Alpaca option trades (2024-2026, trades with prints
near 15:58): 30 DTE model vs real return correlation 0.999 (real +6.7% vs
model +6.1% per trade); 14 DTE correlation 0.996 but the model was ~3 points
per trade too optimistic (*so 14 DTE is overstated).

Conclusion: options do not beat TQQQ for this signal. Shorter expiries raise
return only by raising drawdown and adding -100% trades; option IV falls as
QQQ bounces (vol crush), which is why 2026 is negative for every option
structure but positive for TQQQ.
