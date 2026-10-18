# QuantConnect Integration Guide — Premarket Retest Strategy

This folder contains the complete, production-ready algorithm designed to run directly on **[QuantConnect](https://www.quantconnect.com/)** using real US Equity Options data (AlgoSeek minute-resolution chains, real Greeks, and true historical bid/ask spreads).

---

## Why QuantConnect for Options Backtesting?

As detailed in §7.2 of the [Automation Report](file:///C:/Users/noami/My%20Projects/Auto_Trader/Premarket%20Retest%20Strategy%20%E2%80%94%20Automation%20Report.html):
- **Free Cloud Backtesting**: QuantConnect provides free cloud research and backtesting on US Equities and Equity Options.
- **Real Historical Options Chains (AlgoSeek)**: Includes exact minute-by-minute option prices, bid-ask quotes, implied volatility, Delta, and Gamma.
- **0DTE & 1DTE Support**: Daily expirations on SPY/QQQ are fully modeled from mid-2023 onward.

---

## How to Run on QuantConnect (3 Simple Methods)

### Method 1: Instant Cloud Web IDE (Fastest & 100% Free)

1. Go to [https://www.quantconnect.com/](https://www.quantconnect.com/) and log in (or create a free account).
2. Go to **Lab** -> **New Project** (Python).
3. Open `main.py` in the QuantConnect web editor.
4. Copy the entire contents of [`quantconnect/main.py`](file:///C:/Users/noami/My%20Projects/Auto_Trader/quantconnect/main.py) and paste it into the editor.
5. Click the **Backtest** button (lightning bolt icon in top right).
6. QuantConnect will simulate real-world execution, showing:
   - Realized CAGR, Sharpe Ratio, Max Drawdown
   - Real fills, slippage, and commissions
   - Detailed Option Orders log

---

### Method 2: Link Your GitHub Repository to QuantConnect

QuantConnect natively integrates with GitHub:
1. In your QuantConnect account, open your project settings and click **GitHub Sync**.
2. Connect your repository: `https://github.com/Noamiko613/Auto_Trader`.
3. Select the branch: `feature/quantconnect`.
4. QuantConnect will automatically sync changes whenever you push commits!

---

### Method 3: Local Execution with Lean CLI

If you want to run backtests locally on your PC:
```bash
# 1. Install LEAN engine CLI
pip install lean

# 2. Authenticate with your QuantConnect account
lean login

# 3. Run backtest locally
lean backtest "quantconnect"
```

---

## Strategy Parameters Configurable in `main.py`

You can customize these variables directly in `initialize()`:

| Parameter | Default | Description |
| :--- | :--- | :--- |
| `self.ticker` | `"SPY"` | Underlying asset (`SPY`, `QQQ`, `NVDA`, `TSLA`) |
| `self.contract_type` | `"ITM"` | `"ITM"` (Delta ~0.75-0.80) or `"ATM"` (Delta ~0.50) |
| `self.min_pm_range` | `0.50` | Range gate: skip days with premarket range < $0.50 |
| `self.max_gap_pct` | `0.01` | Skip days with opening gap > 1.0% |
| `self.contracts_qty` | `2` | 2 contracts: banks 1 contract at T1 (HOD/LOD), trails 1 runner |
| `self.enable_type_b`| `True` | Allow Type B (VWAP retests) |
