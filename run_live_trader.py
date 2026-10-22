"""Auto_Trader Live Background Options Trading Daemon.
Connects to Alpaca Paper Trading and continuously monitors the optimized multi-asset
portfolio (QQQ, AMD, AAPL, SPY) using real-time market data.
"""
import os
import sys
import time
import signal
import datetime
import argparse
from typing import List
import pandas as pd
from dotenv import load_dotenv

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.execution.live_engine import LiveTradingEngine
from src.execution.alpaca_executor import AlpacaOptionsExecutor
from src.data_feed.alpaca_feed import get_alpaca_clients, is_alpaca_configured

# Global flag for clean exit
RUNNING = True


def signal_handler(signum, frame):
    global RUNNING
    print("\n[!] Termination signal received. Initiating graceful shutdown...")
    RUNNING = False


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def fetch_latest_bar(stock_client, symbol: str) -> dict:
    """Fetches the most recent 1-minute bar for the given symbol."""
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.data.enums import DataFeed

    now = datetime.datetime.now(datetime.timezone.utc)
    start = now - datetime.timedelta(minutes=15)

    req = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame(amount=1, unit=TimeFrameUnit.Minute),
        start=start,
        end=now,
        feed=DataFeed.IEX
    )
    bars = stock_client.get_stock_bars(req)
    raw = bars.df
    if raw.empty:
        return {}

    if isinstance(raw.index, pd.MultiIndex):
        raw = raw.reset_index(level=0, drop=True)

    # Convert to Eastern Time
    if raw.index.tz is not None:
        raw.index = raw.index.tz_convert("America/New_York").tz_localize(None)

    latest = raw.iloc[-1]
    ts = raw.index[-1]
    return {
        "timestamp": ts,
        "open": float(latest["open"]),
        "high": float(latest["high"]),
        "low": float(latest["low"]),
        "close": float(latest["close"]),
        "volume": float(latest["volume"])
    }


def run_trader(
    symbols: List[str],
    contract_mode: str = "itm",
    poll_interval: int = 15,
    paper: bool = True,
    dry_run: bool = False,
    log_file: str = "logs/live_trader.log"
):
    global RUNNING

    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    def log(msg: str):
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    print("\n" + "=" * 75)
    print("      🚀 AUTO_TRADER LIVE BACKGROUND OPTIONS DAEMON")
    print("=" * 75)
    print(f"Mode:          {'DRY RUN (Simulated)' if dry_run else ('ALPACA PAPER TRADING' if paper else 'LIVE BROKER')}")
    print(f"Symbols:       {symbols}")
    print(f"Contract Mode: {contract_mode.upper()} (Deep ITM Delta ~0.80)")
    print(f"Poll Interval: {poll_interval}s")
    print(f"Log Output:    {log_file}")
    print(f"Trade Journal: logs/trade_log.txt (JSON: logs/trades.json)")
    print("=" * 75 + "\n")

    if not dry_run and not is_alpaca_configured():
        print("[!] ERROR: Alpaca API credentials not configured in .env.")
        print("    Please check ALPACA_API_KEY and ALPACA_SECRET_KEY in .env.")
        return

    # Initialize Engine & Clients
    executor = AlpacaOptionsExecutor(paper=paper) if not dry_run else None
    stock_client, _ = get_alpaca_clients() if not dry_run else (None, None)

    if executor:
        acc = executor.get_account_summary()
        log(f"Alpaca Account Connected: {acc['account_number']} | Cash: ${acc['cash']:,.2f} | Buying Power: ${acc['buying_power']:,.2f}")

    engine = LiveTradingEngine(
        symbols=symbols,
        contract_mode=contract_mode,
        paper=paper,
        dry_run=dry_run,
        log_callback=log
    )

    log("Live Trading Engine initialized. Monitoring started...")

    last_processed_bar_ts = {s: None for s in symbols}
    heartbeat_counter = 0

    while RUNNING:
        try:
            # Check market clock
            now_et = datetime.datetime.now()
            clock = executor.get_market_clock() if executor else {"is_open": True}
            is_market_open = clock.get("is_open", False)

            # Heartbeat output every ~60 seconds
            heartbeat_counter += 1
            if heartbeat_counter >= max(1, 60 // poll_interval):
                heartbeat_counter = 0
                status_str = "MARKET OPEN" if is_market_open else "MARKET CLOSED"
                active_states = []
                for s in symbols:
                    st = engine.assets[s]
                    pos = f"IN_POS({st.direction.value})" if st.state.value == "IN_POSITION" else st.state.value
                    active_states.append(f"{s}:{pos}")
                log(f"HEARTBEAT [{status_str}] — States: {' | '.join(active_states)}")

            # Ingest live bars during trading day
            if stock_client:
                for s in symbols:
                    try:
                        bar = fetch_latest_bar(stock_client, s)
                        if not bar:
                            continue

                        bar_ts = bar["timestamp"]
                        # Only feed when a new 1-minute timestamp arrives
                        if last_processed_bar_ts[s] != bar_ts:
                            last_processed_bar_ts[s] = bar_ts
                            engine.on_new_bar(s, bar)

                    except Exception as e:
                        log(f"[!] Warning reading live bar for {s}: {e}")

            # Sleep until next poll
            for _ in range(poll_interval):
                if not RUNNING:
                    break
                time.sleep(1)

        except Exception as e:
            log(f"[!] Exception in main loop: {e}")
            time.sleep(5)

    if "engine" in locals() and hasattr(engine, "trade_logger"):
        engine.trade_logger.sync_all()
    log("Shutdown complete. All state and trade logs persisted.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auto_Trader Live Background Daemon")
    parser.add_argument("--symbols", nargs="+", default=["QQQ", "AMD", "AAPL", "SPY", "TSLA", "NVDA", "GOOGL", "AMZN", "META", "ORCL", "MSFT"], help="Symbols to trade")
    parser.add_argument("--mode", type=str, default="itm", choices=["itm", "1dte", "stock"], help="Contract mode")
    parser.add_argument("--poll-interval", type=int, default=15, help="Poll interval in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Simulate signals without placing real broker orders")
    parser.add_argument("--live", dest="paper", action="store_false", default=True, help="Trade on live funded account (Default: Paper)")
    parser.add_argument("--log", type=str, default="logs/live_trader.log", help="Log file path")

    args = parser.parse_args()

    run_trader(
        symbols=args.symbols,
        contract_mode=args.mode,
        poll_interval=args.poll_interval,
        paper=args.paper,
        dry_run=args.dry_run,
        log_file=args.log
    )
