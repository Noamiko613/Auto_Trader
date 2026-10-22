import argparse
import os
import json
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
from src.reporting.dashboard_generator import generate_dashboard_html


ASSET_PROFILES = {
    "QQQ": {
        "enable_type_b": False,
        "require_confluence_a": False,
        "direction_filter": "both",
        "max_loss_per_trade": 0.0,
        "description": "Star performer: Type A PM level retests in both directions"
    },
    "AMD": {
        "enable_type_b": True,
        "require_confluence_a": False,
        "direction_filter": "both",
        "max_loss_per_trade": 0.0,
        "description": "Highest dollar PnL: Type A + Type B VWAP retests in both directions"
    },
    "AAPL": {
        "enable_type_b": False,
        "require_confluence_a": False,
        "direction_filter": "long_only",
        "max_loss_per_trade": 100.0,
        "description": "Optimized: Type A longs-only with $100 loss cap (eliminates losing short chop)"
    },
    "SPY": {
        "enable_type_b": True,
        "require_confluence_a": True,
        "direction_filter": "long_only",
        "max_loss_per_trade": 0.0,
        "description": "Optimized: A+ Confluence & Type B longs-only (80% win rate)"
    },
    "TSLA": {
        "enable_type_b": False,
        "require_confluence_a": False,
        "direction_filter": "both",
        "max_loss_per_trade": 150.0,
        "description": "High beta: Type A breakout retests only with $150 loss cap"
    },
    "NVDA": {
        "enable_type_b": False,
        "require_confluence_a": True,
        "direction_filter": "long_only",
        "max_loss_per_trade": 80.0,
        "description": "Filtered: Confluence longs with tight $80 loss cap"
    }
}


def run_single_backtest(
    symbol: str,
    days: int,
    contract_mode: str,
    enable_type_b: bool = True,
    require_confluence_a: bool = False,
    direction_filter: str = "both",
    max_loss_per_trade: float = 0.0,
    data_source: str = "auto",
    dataset: str = "DBEQ.BASIC",
    starting_balance: float = 25000.0
) -> dict:
    """Executes a single backtest run and returns structured results."""
    print(f"[*] Running: Symbol={symbol} | Mode={contract_mode.upper()} | TypeB={enable_type_b} | Confluence={require_confluence_a} | Dir={direction_filter} | MaxLoss=${max_loss_per_trade}...")
    
    if data_source == "databento" or (data_source == "auto" and is_databento_configured()):
        try:
            df = fetch_databento_stock_bars(symbol=symbol, days=days, dataset=dataset)
        except Exception as e:
            print(f"[!] Databento fetch notice: {e}")
            if is_alpaca_configured():
                df = fetch_alpaca_stock_bars(symbol=symbol, days=days)
            else:
                df = load_intraday_data(symbol=symbol, days=days)
    elif data_source == "alpaca" or (data_source == "auto" and is_alpaca_configured()):
        try:
            df = fetch_alpaca_stock_bars(symbol=symbol, days=days)
        except Exception as e:
            df = load_intraday_data(symbol=symbol, days=days)
    else:
        df = load_intraday_data(symbol=symbol, days=days)

    cerebro = bt.Cerebro()
    cerebro.broker.setcash(starting_balance)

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
        contracts=2,
        print_log=False
    )

    strats = cerebro.run()
    strat = strats[0]

    trades = strat.trade_records
    setups = strat.setup_records

    # Attach symbol to each trade record
    for t in trades:
        t["symbol"] = symbol
        t["contract_mode"] = contract_mode

    total_trades = len(trades)
    winners = [t for t in trades if t["is_winner"]]
    losers = [t for t in trades if not t["is_winner"]]

    win_count = len(winners)
    loss_count = len(losers)
    win_rate = (win_count / total_trades * 100.0) if total_trades > 0 else 0.0

    net_pnl = sum(t["option_net_pnl"] for t in trades)
    win_dollars = sum(t["option_net_pnl"] for t in winners)
    loss_dollars = abs(sum(t["option_net_pnl"] for t in losers))
    profit_factor = (win_dollars / loss_dollars) if loss_dollars > 0 else (float("inf") if win_dollars > 0 else 0.0)

    avg_win = (win_dollars / win_count) if win_count > 0 else 0.0
    avg_loss = (loss_dollars / loss_count) if loss_count > 0 else 0.0
    realized_r = (avg_win / avg_loss) if avg_loss > 0 else 0.0
    expectancy = (net_pnl / total_trades) if total_trades > 0 else 0.0

    # Breakdown by setup type
    cat_stats = {}
    for t in trades:
        stype = t.get("setup_type", "OTHER")
        if stype not in cat_stats:
            cat_stats[stype] = {"trades": 0, "wins": 0, "net_pnl": 0.0}
        cat_stats[stype]["trades"] += 1
        cat_stats[stype]["net_pnl"] += t.get("option_net_pnl", 0.0)
        if t["is_winner"]:
            cat_stats[stype]["wins"] += 1

    for stype, d in cat_stats.items():
        d["win_rate"] = (d["wins"] / d["trades"] * 100.0) if d["trades"] > 0 else 0.0

    run_summary = {
        "run_name": f"{symbol}_{contract_mode.upper()}",
        "symbol": symbol,
        "contract_mode": contract_mode,
        "days": days,
        "bars_loaded": len(df),
        "total_setups": len(setups),
        "trades": total_trades,
        "wins": win_count,
        "losses": loss_count,
        "win_rate": win_rate,
        "net_pnl": round(net_pnl, 2),
        "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else 999.0,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "realized_r": round(realized_r, 2),
        "expectancy": round(expectancy, 2),
        "setup_breakdown": cat_stats,
        "trades_list": trades
    }

    return run_summary


def run_pipeline(
    symbols: list = None,
    modes: list = None,
    days: int = 60,
    data_source: str = "auto",
    dataset: str = "DBEQ.BASIC",
    optimize_assets: bool = True,
    starting_balance: float = 25000.0,
    output_dir: str = "reports"
):
    symbols = symbols or ["QQQ", "AMD", "AAPL", "SPY", "TSLA", "NVDA", "GOOGL", "AMZN", "META", "ORCL", "MSFT"]
    modes = modes or ["itm"]

    os.makedirs(output_dir, exist_ok=True)
    runs_dir = os.path.join(output_dir, "runs")
    os.makedirs(runs_dir, exist_ok=True)

    print("\n=======================================================")
    print("STARTING PREMARKET RETEST AUTOMATED PIPELINE")
    print(f"Symbols: {symbols} | Modes: {modes} | Days: {days} | Source: {data_source.upper()}")
    print(f"Asset-Specific Optimization: {'ENABLED' if optimize_assets else 'DISABLED'}")
    print(f"Starting Capital: ${starting_balance:,.2f}")
    print("=======================================================\n")

    pipeline_runs = []
    all_trades = []

    for sym in symbols:
        for mode in modes:
            profile = ASSET_PROFILES.get(sym, {}) if optimize_assets else {}
            enable_type_b = profile.get("enable_type_b", True)
            require_confluence = profile.get("require_confluence_a", False)
            direction_filter = profile.get("direction_filter", "both")
            max_loss = profile.get("max_loss_per_trade", 0.0)
            
            try:
                run_res = run_single_backtest(
                    symbol=sym,
                    days=days,
                    contract_mode=mode,
                    enable_type_b=enable_type_b,
                    require_confluence_a=require_confluence,
                    direction_filter=direction_filter,
                    max_loss_per_trade=max_loss,
                    data_source=data_source,
                    dataset=dataset,
                    starting_balance=starting_balance
                )

                run_json_path = os.path.join(runs_dir, f"{sym}_{mode}.json")
                with open(run_json_path, "w", encoding="utf-8") as f:
                    json.dump(run_res, f, indent=2, default=str)

                run_trades = run_res["trades_list"]
                if run_trades:
                    run_csv_path = os.path.join(runs_dir, f"{sym}_{mode}_trades.csv")
                    pd.DataFrame(run_trades).to_csv(run_csv_path, index=False)
                    all_trades.extend(run_trades)

                pipeline_runs.append(run_res)
                print(f"[✓] Completed {sym} ({mode.upper()}): {run_res['trades']} trades | WR: {run_res['win_rate']:.1f}% | Net PnL: ${run_res['net_pnl']:.2f} | PF: {run_res['profit_factor']}")

            except Exception as e:
                print(f"[✗] Error running {sym} ({mode}): {e}")

    total_pipeline_trades = len(all_trades)
    total_net_pnl = sum(r["net_pnl"] for r in pipeline_runs)
    final_balance = starting_balance + total_net_pnl
    portfolio_win_count = sum(r["wins"] for r in pipeline_runs)
    portfolio_wr = (portfolio_win_count / total_pipeline_trades * 100.0) if total_pipeline_trades > 0 else 0.0

    # 1. Generate Summary Markdown File (reports/pipeline_summary.md)
    summary_md_path = os.path.join(output_dir, "pipeline_summary.md")
    with open(summary_md_path, "w", encoding="utf-8") as f:
        f.write("# Premarket Retest Strategy — Pipeline Comparison Summary\n\n")
        f.write(f"- **Starting Balance**: `${starting_balance:,.2f}`\n")
        f.write(f"- **Final Balance**: `${final_balance:,.2f}`\n")
        f.write(f"- **Total Net Strategy PnL**: `${total_net_pnl:,.2f}` ({'+' if total_net_pnl>=0 else ''}{total_net_pnl/starting_balance*100:.2f}%)\n")
        f.write(f"- **Total Trades Across Pipeline**: `{total_pipeline_trades}`\n")
        f.write(f"- **Portfolio Win Rate**: `{portfolio_wr:.1f}%`\n\n")

        f.write("## Category & Symbol Comparison Matrix\n\n")
        f.write("| Category / Symbol | Mode | Trades | Win Rate | Profit Factor | Net PnL ($) | Expectancy ($/tr) |\n")
        f.write("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n")
        for r in pipeline_runs:
            f.write(f"| **{r['symbol']}** | `{r['contract_mode'].upper()}` | {r['trades']} | {r['win_rate']:.1f}% | {r['profit_factor']:.2f} | **${r['net_pnl']:,.2f}** | ${r['expectancy']:.2f} |\n")

        f.write("\n## Setup Hierarchy Breakdown Across All Trades\n\n")
        global_setups = {}
        for t in all_trades:
            stype = t.get("setup_type", "OTHER")
            if stype not in global_setups:
                global_setups[stype] = {"trades": 0, "wins": 0, "net_pnl": 0.0}
            global_setups[stype]["trades"] += 1
            global_setups[stype]["net_pnl"] += t.get("option_net_pnl", 0.0)
            if t["is_winner"]:
                global_setups[stype]["wins"] += 1

        f.write("| Setup Tier | Trades | Win Rate | Net PnL ($) | Expectancy ($/tr) |\n")
        f.write("| :--- | :--- | :--- | :--- | :--- |\n")
        for stype, d in sorted(global_setups.items()):
            wr = (d["wins"] / d["trades"] * 100.0) if d["trades"] > 0 else 0.0
            exp = (d["net_pnl"] / d["trades"]) if d["trades"] > 0 else 0.0
            f.write(f"| **{stype}** | {d['trades']} | {wr:.1f}% | **${d['net_pnl']:,.2f}** | ${exp:.2f} |\n")

    print(f"\n[+] Master Summary Markdown written to: {summary_md_path}")

    # 2. Generate Interactive HTML Dashboard (reports/dashboard.html)
    dashboard_html_path = os.path.join(output_dir, "dashboard.html")
    generate_dashboard_html(
        starting_balance=starting_balance,
        runs_data=pipeline_runs,
        all_trades=all_trades,
        output_path=dashboard_html_path
    )

    print("\n=======================================================")
    print("PIPELINE EXECUTION COMPLETE")
    print(f"Starting Balance: ${starting_balance:,.2f}  ──►  Final Balance: ${final_balance:,.2f}")
    print(f"Total Net Profit: ${total_net_pnl:,.2f} | Total Trades: {total_pipeline_trades} | Win Rate: {portfolio_wr:.1f}%")
    print(f"Summary Report:   {summary_md_path}")
    print(f"HTML Dashboard:   {dashboard_html_path}")
    print("=======================================================\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Premarket Retest Multi-Asset Pipeline")
    parser.add_argument("--symbols", nargs="+", default=["QQQ", "AMD", "AAPL", "SPY"], help="Symbols to test")
    parser.add_argument("--all-symbols", action="store_true", help="Include all 6 symbols (QQQ, AMD, AAPL, SPY, TSLA, NVDA)")
    parser.add_argument("--modes", nargs="+", default=["itm"], help="Contract modes (itm, 1dte, stock)")
    parser.add_argument("--days", type=int, default=60, help="Days of history")
    parser.add_argument("--data-source", type=str, default="auto", choices=["auto", "databento", "alpaca", "yfinance"], help="Market data source")
    parser.add_argument("--dataset", type=str, default="DBEQ.BASIC", help="Databento dataset (DBEQ.BASIC, EQUS.SIP, XNAS.ITCH)")
    parser.add_argument("--no-optimize", dest="optimize_assets", action="store_false", default=True, help="Disable empirical asset-specific profiles")
    parser.add_argument("--balance", type=float, default=25000.0, help="Starting balance")

    args = parser.parse_args()
    symbols_to_run = ["QQQ", "AMD", "AAPL", "SPY", "TSLA", "NVDA"] if args.all_symbols else args.symbols

    run_pipeline(
        symbols=symbols_to_run,
        modes=args.modes,
        days=args.days,
        data_source=args.data_source,
        dataset=args.dataset,
        optimize_assets=args.optimize_assets,
        starting_balance=args.balance
    )
