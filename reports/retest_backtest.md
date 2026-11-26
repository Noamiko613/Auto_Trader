# VWAP / Premarket-Level Retest with Tight Stops — Backtest (Nov 26, 2026)

Tool: `tools/backtest_level_retest.py`. QQQ + SPY 1-minute bars, Jan 2020 – Nov 2026
(in-sample 2020–2023, out-of-sample 2024–2026). Entry at the close of a 1m bar
that wicks into the level and closes back on the trend side (trend = last 3
completed 5m closes on that side of VWAP and a >=1 ATR excursion since the last
touch, or a 5m close through the premarket high/low). Tight stop just beyond
the wick, fixed-R target or hold, optional breakeven, max 2 trades/day, stop
after a loss, flat 15:50. Priced as the live executor's option (next-day expiry,
1.5% ITM), spread + fees, $0.02 stop slippage. Results per 1 contract.

Sweep: 180 configs (level VWAP / PM / both x stop 0.1/0.25/0.5 ATR x target
1/1.5/2/3R/hold x breakeven on/off x EMA trend filter on/off).

* **0 of 180 configs were profitable** in-sample or out-of-sample after costs.
* **0 of 180 were profitable out-of-sample even before costs** (option mid-price change).
* Best VWAP config (0.1 ATR stop, 1R target): 1,715 trades, 50.7% of trades reach
  +1R before -1R on the underlying -> a coin flip. Average risk ~$25/contract,
  average spread+fee cost ~$6/trade (~25% of the risk), net -$7/trade.
* Premarket-level retests were worse (OUT: 31.8% win at 2R, -0.08R per trade
  before costs).

Conclusion: a wick retest of VWAP or the premarket level does not predict the
next move on QQQ/SPY 1-minute data; tight stops turn the result into ~50/50
noise, and option costs are a large fraction of a tight stop.
