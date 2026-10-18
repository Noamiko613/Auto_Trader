import argparse
import sys
import pandas as pd
import backtrader as bt
from src.data_feed import (
    load_intraday_data,
    PremarketDataFeed,
    is_alpaca_configured,
    fetch_alpaca_stock_bars,
    is_databento_configured,
    fetch_databento_stock_bars
)
from src.strategy.premarket_retest import PremarketRetestStrategy


def run_backtest(
    symbol: str = "SPY",
    days: int = 28,
    contract_mode: str = "itm",
    data_source: str = "auto",
    dataset: str = "DBEQ.BASIC",
    enable_type_b: bool = True,
    require_confluence_a: bool = False,
    direction_filter: str = "both",
    max_loss_per_trade: float = 0.0,
    csv_out: str = "trade_log.csv"
):
    print(f"\n=======================================================")
    print(f"PREMARKET RETEST STRATEGY OPTIMIZED BACKTEST")
    print(f"Instrument: {symbol} | Days: {days} | Contract: {contract_mode.upper()}")
    print(f"Type B: {enable_type_b} | Confluence: {require_confluence_a} | Direction: {direction_filter} | MaxLoss: ${max_loss_per_trade:.2f}")
    print(f"=======================================================\n")

    # Select data source: Databento, Alpaca, or yfinance fallback
    if data_source == "databento" or (data_source == "auto" and is_databento_configured()):
        print(f"[*] Data Source: DATABENTO API (dataset: {dataset})")
        try:
            df = fetch_databento_stock_bars(symbol=symbol, days=days, dataset=dataset)
        except Exception as e:
            print(f"[!] Databento fetch notice: {e}")
            print("[*] Falling back to Alpaca / local cache...")
            if is_alpaca_configured():
                df = fetch_alpaca_stock_bars(symbol=symbol, days=days)
            else:
                df = load_intraday_data(symbol=symbol, days=days)
    elif data_source == "alpaca" or (data_source == "auto" and is_alpaca_configured()):
        print(f"[*] Data Source: ALPACA API (credentials detected in .env)")
        try:
            df = fetch_alpaca_stock_bars(symbol=symbol, days=days)
        except Exception as e:
            print(f"[!] Alpaca fetch notice: {e}")
            print("[*] Falling back to local cache / yfinance...")
            df = load_intraday_data(symbol=symbol, days=days)
    else:
        print(f"[*] Data Source: LOCAL CACHE / YFINANCE")
        df = load_intraday_data(symbol=symbol, days=days)

    print(f"[+] Loaded {len(df)} 1-minute bars across {df.index.normalize().nunique()} trading days.\n")

    cerebro = bt.Cerebro()
    cerebro.broker.setcash(25000.0)

    data0 = PremarketDataFeed(dataname=df, name=f"{symbol}_1m")
    cerebro.adddata(data0)
    cerebro.resampledata(data0, timeframe=bt.TimeFrame.Minutes, compression=5, name=f"{symbol}_5m")

    cerebro.addstrategy(
        PremarketRetestStrategy,
        enable_type_b=enable_type_b,
        require_confluence_for_type_a=require_confluence_a,
        direction_filter=direction_filter,
        max_loss_per_trade=max_loss_per_trade,
        contract_mode=contract_mode.lower(),
        contracts=2,  # 2 contracts: enables 1 trim at T1 + 1 runner
        print_log=False
    )

    print("[*] Running strategy backtest...")
    strats = cerebro.run()
    strat = strats[0]
    print("[+] Backtest completed!\n")

    trades = strat.trade_records
    setups = strat.setup_records

    total_setups = len(setups)
    retested_setups = sum(1 for s in setups if s.get("retested", False))
    retest_arrival_rate = (retested_setups / total_setups * 100.0) if total_setups > 0 else 0.0

    print("-------------------------------------------------------")
    print("SETUPS & ARRIVAL RATE ANALYSIS")
    print("-------------------------------------------------------")
    print(f"Total Confirmed Breakouts:     {total_setups}")
    print(f"Breakouts With Retest Entry:   {retested_setups}")
    print(f"Retest Arrival Rate:           {retest_arrival_rate:.1f}%")
    if total_setups > retested_setups:
        print(f"Missed Moves (No Retest):      {total_setups - retested_setups} (avoided chasing)")
    print()

    if not trades:
        print("[!] No trades were executed in this backtesting period.")
        return

    trade_df = pd.DataFrame(trades)
    if csv_out:
        trade_df.to_csv(csv_out, index=False)
        print(f"[+] Detailed trade log saved to: {csv_out}")

    total_trades = len(trade_df)
    winners = trade_df[trade_df["is_winner"] == True]
    losers = trade_df[trade_df["is_winner"] == False]

    win_count = len(winners)
    loss_count = len(losers)
    win_rate = (win_count / total_trades) * 100.0

    net_pnl = trade_df["option_net_pnl"].sum()
    banked_trim_total = trade_df["banked_trim_pnl"].sum()
    runner_total = trade_df["runner_net_pnl"].sum()
    t1_hit_count = trade_df["t1_hit"].sum()

    avg_win = winners["option_net_pnl"].mean() if win_count > 0 else 0.0
    avg_loss = abs(losers["option_net_pnl"].mean()) if loss_count > 0 else 0.0
    realized_r = (avg_win / avg_loss) if avg_loss > 0 else 0.0

    total_win_dollars = winners["option_net_pnl"].sum() if win_count > 0 else 0.0
    total_loss_dollars = abs(losers["option_net_pnl"].sum()) if loss_count > 0 else 0.0
    profit_factor = (total_win_dollars / total_loss_dollars) if total_loss_dollars > 0 else float("inf")

    expectancy_per_trade = net_pnl / total_trades if total_trades > 0 else 0.0

    print("-------------------------------------------------------")
    print(f"OVERALL PERFORMANCE SUMMARY ({contract_mode.upper()})")
    print("-------------------------------------------------------")
    print(f"Total Trades Taken:            {total_trades}")
    print(f"Win Rate:                      {win_rate:.1f}% ({win_count} W / {loss_count} L)")
    print(f"T1 Target (HOD/LOD) Hit Rate:  {t1_hit_count}/{total_trades} ({t1_hit_count/total_trades*100:.1f}%)")
    print(f"Realized Payoff Ratio (R):     {realized_r:.2f} : 1")
    print(f"Average Win:                   ${avg_win:.2f}")
    print(f"Average Loss:                  ${avg_loss:.2f}")
    print(f"Profit Factor:                 {profit_factor:.2f}")
    print(f"Banked Trim Profit (T1):       ${banked_trim_total:.2f}")
    print(f"Runner Profit (T2/Trail):      ${runner_total:.2f}")
    print(f"Net Total Strategy PnL:        ${net_pnl:.2f}")
    print(f"Expectancy Per Trade:          ${expectancy_per_trade:.2f}")
    print()

    print("-------------------------------------------------------")
    print("SETUP HIERARCHY BREAKDOWN (A+ vs Type A vs Type B)")
    print("-------------------------------------------------------")
    by_setup = trade_df.groupby("setup_type")
    for stype, group in by_setup:
        st_count = len(group)
        st_win = len(group[group["is_winner"] == True])
        st_wr = (st_win / st_count) * 100.0
        st_net = group["option_net_pnl"].sum()
        st_w_d = group[group["is_winner"] == True]["option_net_pnl"].sum()
        st_l_d = abs(group[group["is_winner"] == False]["option_net_pnl"].sum())
        st_pf = (st_w_d / st_l_d) if st_l_d > 0 else (float("inf") if st_w_d > 0 else 0.0)
        print(f"• {stype:<18}: {st_count:>2} trades | WR: {st_wr:>5.1f}% | Net PnL: ${st_net:>8.2f} | PF: {st_pf:.2f}")
    print("=======================================================\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Premarket Retest Strategy Optimized Backtest")
    parser.add_argument("--symbol", type=str, default="SPY", help="Ticker symbol (default: SPY)")
    parser.add_argument("--days", type=int, default=28, help="Days of 1m intraday history (default: 28)")
    parser.add_argument("--contract-mode", type=str, default="itm", choices=["0dte", "1dte", "itm", "stock"], help="Contract type")
    parser.add_argument("--data-source", type=str, default="auto", choices=["auto", "databento", "alpaca", "yfinance"], help="Market data source")
    parser.add_argument("--dataset", type=str, default="DBEQ.BASIC", help="Databento dataset (default: DBEQ.BASIC, or EQUS.SIP, XNAS.ITCH)")
    parser.add_argument("--disable-type-b", action="store_true", help="Disable Type B (VWAP retest)")
    parser.add_argument("--require-confluence-a", action="store_true", help="Only take Type A if VWAP aligns (A+ Confluence)")
    parser.add_argument("--direction", type=str, default="both", choices=["both", "long_only", "short_only"], help="Trade direction filter")
    parser.add_argument("--max-loss", type=float, default=0.0, help="Max loss per trade in dollars (0 = disabled)")
    parser.add_argument("--csv", type=str, default="trade_log.csv", help="CSV export filename")

    args = parser.parse_args()
    run_backtest(
        symbol=args.symbol,
        days=args.days,
        contract_mode=args.contract_mode,
        data_source=args.data_source,
        dataset=args.dataset,
        enable_type_b=not args.disable_type_b,
        require_confluence_a=args.require_confluence_a,
        direction_filter=args.direction,
        max_loss_per_trade=args.max_loss,
        csv_out=args.csv
    )
