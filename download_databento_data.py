"""
Bulk Data Downloader for Databento
Fetches and caches extensive 1-minute historical intraday data for Backtrader backtesting.
Once downloaded, data is stored locally in data/databento/ and reused with 0 API calls.
"""
import argparse
import sys
import os
import pandas as pd
from src.data_feed.databento_feed import (
    is_databento_configured,
    fetch_databento_stock_bars
)


def main():
    parser = argparse.ArgumentParser(description="Bulk Databento Historical Data Downloader & Cache")
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=["QQQ", "SPY", "NVDA", "AAPL", "TSLA", "AMD"],
        help="List of symbols to download (default: QQQ SPY NVDA AAPL TSLA AMD)"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=60,
        help="Number of days of 1-minute historical data (default: 60)"
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default="DBEQ.BASIC",
        choices=["DBEQ.BASIC", "EQUS.SIP", "XNAS.ITCH"],
        help="Databento dataset (default: DBEQ.BASIC)"
    )

    args = parser.parse_args()

    print("\n=======================================================")
    print("DATABENTO BULK DATA DOWNLOADER & LOCAL CACHE")
    print(f"Symbols: {args.symbols}")
    print(f"History: {args.days} days | Dataset: {args.dataset}")
    print("Local Storage: data/databento/")
    print("=======================================================\n")

    if not is_databento_configured():
        print("[!] ERROR: DATABENTO_API_KEY is not configured or is a placeholder in .env.")
        print("[!] Please open .env and set your Databento API key (e.g. DATABENTO_API_KEY=db-...).")
        sys.exit(1)

    success_count = 0
    total_bars = 0

    for symbol in args.symbols:
        print(f"\n--- Processing {symbol} ({args.days} days) ---")
        try:
            df = fetch_databento_stock_bars(
                symbol=symbol,
                days=args.days,
                dataset=args.dataset
            )
            success_count += 1
            total_bars += len(df)
            print(f"[✓] {symbol} ready: {len(df)} 1-minute bars loaded.")
        except Exception as e:
            print(f"[✗] Failed to fetch {symbol}: {e}")

    print("\n=======================================================")
    print("BULK DOWNLOAD SUMMARY")
    print(f"Completed: {success_count}/{len(args.symbols)} symbols successfully cached.")
    print(f"Total Bars in Local Cache: {total_bars:,}")
    print("=======================================================\n")


if __name__ == "__main__":
    main()
