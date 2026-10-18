import argparse
import sys
import pandas as pd
import backtrader as bt
from src.data_feed.intraday_feed import load_intraday_data, PremarketDataFeed
from src.strategy.premarket_retest import PremarketRetestStrategy
from src.execution.options_model import FrictionScenario


def run_backtest(
    symbol: str = "SPY",
    days: int = 30,
    friction: str = "mid",
    enable_type_b: bool = True,
    csv_out: str = "trade_log.csv"
):
    print(f"\n=======================================================")
    print(f"PREMARKET RETEST STRATEGY BACKTEST")
    print(f"Instrument: {symbol} | Days: {days} | Friction: {friction.upper()} | Type B: {enable_type_b}")
    print(f"=======================================================\n")

    # 1. Load intraday data
    print(f"[*] Fetching and processing 1-min intraday data with premarket levels...")
    df = load_intraday_data(symbol=symbol, days=days)
    print(f"[+] Loaded {len(df)} 1-minute bars across {df.index.normalize().nunique()} trading days.\n")

    # 2. Setup Cerebro
    cerebro = bt.Cerebro()
    cerebro.broker.setcash(25000.0)

    data0 = PremarketDataFeed(dataname=df, name=f"{symbol}_1m")
    cerebro.adddata(data0)
    cerebro.resampledata(data0, timeframe=bt.TimeFrame.Minutes, compression=5, name=f"{symbol}_5m")

    # Map friction scenario
    fric_enum = {
        "frictionless": FrictionScenario.FRICTIONLESS,
        "low": FrictionScenario.LOW,
        "mid": FrictionScenario.MID,
        "high": FrictionScenario.HIGH
    }.get(friction.lower(), FrictionScenario.MID)

    cerebro.addstrategy(
        PremarketRetestStrategy,
        enable_type_b=enable_type_b,
        friction_scenario=fric_enum,
        print_log=False
    )

    print("[*] Running strategy backtest...")
    strats = cerebro.run()
    strat = strats[0]
    print("[+] Backtest completed!\n")

    # 3. Analyze Results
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

    gross_pnl = trade_df["option_gross_pnl"].sum()
    total_friction = trade_df["total_friction"].sum()
    net_pnl = trade_df["option_net_pnl"].sum()

    avg_win = winners["option_net_pnl"].mean() if win_count > 0 else 0.0
    avg_loss = abs(losers["option_net_pnl"].mean()) if loss_count > 0 else 0.0
    realized_r = (avg_win / avg_loss) if avg_loss > 0 else 0.0

    total_win_dollars = winners["option_net_pnl"].sum() if win_count > 0 else 0.0
    total_loss_dollars = abs(losers["option_net_pnl"].sum()) if loss_count > 0 else 0.0
    profit_factor = (total_win_dollars / total_loss_dollars) if total_loss_dollars > 0 else float("inf")

    expectancy_per_trade = net_pnl / total_trades if total_trades > 0 else 0.0

    print("-------------------------------------------------------")
    print("OVERALL PERFORMANCE SUMMARY (0DTE OPTIONS)")
    print("-------------------------------------------------------")
    print(f"Total Trades Taken:            {total_trades}")
    print(f"Win Rate:                      {win_rate:.1f}% ({win_count} W / {loss_count} L)")
    print(f"Realized Payoff Ratio (R):     {realized_r:.2f} : 1")
    print(f"Average Win:                   ${avg_win:.2f}")
    print(f"Average Loss:                  ${avg_loss:.2f}")
    print(f"Profit Factor:                 {profit_factor:.2f}")
    print(f"Gross 0DTE Option PnL:         ${gross_pnl:.2f}")
    print(f"Total Friction (Spread/Theta): ${total_friction:.2f}")
    print(f"Net 0DTE Option PnL:           ${net_pnl:.2f}")
    print(f"Expectancy Per Trade:          ${expectancy_per_trade:.2f}")
    print()

    # 4. Setup Hierarchy Breakdown: A+ Confluence vs Type A vs Type B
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
    parser = argparse.ArgumentParser(description="Premarket Retest Strategy Backtest")
    parser.add_argument("--symbol", type=str, default="SPY", help="Ticker symbol (default: SPY)")
    parser.add_argument("--days", type=int, default=30, help="Days of 1m intraday history (default: 30)")
    parser.add_argument("--friction", type=str, default="mid", choices=["frictionless", "low", "mid", "high"])
    parser.add_argument("--disable-type-b", action="store_true", help="Disable Type B (VWAP retest)")
    parser.add_argument("--csv", type=str, default="trade_log.csv", help="CSV export filename")

    args = parser.parse_args()
    run_backtest(
        symbol=args.symbol,
        days=args.days,
        friction=args.friction,
        enable_type_b=not args.disable_type_b,
        csv_out=args.csv
    )
