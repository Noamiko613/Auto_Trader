"""Auto_Trader Live Background Options Trading Daemon.

Connects to Alpaca Paper Trading and monitors the QQQ/SPY premarket-retest
strategy using completed 1-minute bars. On startup it bootstraps the true
04:00-09:30 levels, seeds the current session's history, and reconciles any
position left open by a previous process.
"""
import os
import sys
import time
import signal
import datetime
import argparse
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.execution.live_engine import LiveTradingEngine
from src.execution.alpaca_executor import AlpacaOptionsExecutor
from src.data_feed.alpaca_feed import get_alpaca_clients, is_alpaca_configured

ET_TZ = ZoneInfo("America/New_York")
SESSION_START = datetime.time(4, 0)   # extended-hours level formation
RTH_OPEN = datetime.time(9, 30)

# Global flag for clean exit
RUNNING = True


def signal_handler(signum, frame):
    global RUNNING
    print("\n[!] Termination signal received. Initiating graceful shutdown...")
    RUNNING = False


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def now_et() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).astimezone(ET_TZ)


def fetch_bars(
    stock_client,
    symbol: str,
    start: datetime.datetime,
    end: datetime.datetime,
) -> List[dict]:
    """Fetch 1-minute bars for a range and return ET-naive bar dictionaries."""
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.data.enums import DataFeed

    req = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame(amount=1, unit=TimeFrameUnit.Minute),
        start=start,
        end=end,
        feed=DataFeed.IEX,
    )
    bars = stock_client.get_stock_bars(req)
    raw = bars.df
    if raw is None or raw.empty:
        return []

    if isinstance(raw.index, pd.MultiIndex):
        raw = raw.reset_index(level=0, drop=True)

    if raw.index.tz is not None:
        raw.index = raw.index.tz_convert("America/New_York").tz_localize(None)
    raw = raw.sort_index()

    result = []
    for ts, row in raw.iterrows():
        result.append({
            "timestamp": pd.Timestamp(ts),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row.get("volume", 0.0) or 0.0),
        })
    return result


def seed_session(
    engine: LiveTradingEngine,
    stock_client,
    symbols: List[str],
    current_et: datetime.datetime,
    log,
) -> Dict[str, Optional[pd.Timestamp]]:
    """Warm the engine with today's completed bars without trading history.

    ``warmup=True`` rebuilds PMH/PML, day-open gates, VWAP/EMA/ATR, and the
    5-minute series, but suppresses historical entries/exits.
    """
    last_processed: Dict[str, Optional[pd.Timestamp]] = {s: None for s in symbols}
    now_naive = current_et.replace(tzinfo=None)

    if current_et.time() < SESSION_START:
        log("Startup before 04:00 ET; no session history to seed yet.")
        return last_processed

    start = datetime.datetime.combine(current_et.date(), SESSION_START, tzinfo=ET_TZ)

    for symbol in symbols:
        try:
            engine.bootstrap_premarket(symbol, stock_client, current_et.date())
            bars = fetch_bars(stock_client, symbol, start, current_et)
            seeded = 0
            for bar in bars:
                bar_ts = pd.Timestamp(bar["timestamp"])
                # Only feed bars whose full minute has completed.
                if bar_ts + pd.Timedelta(minutes=1) > pd.Timestamp(now_naive):
                    continue
                engine.on_new_bar(symbol, bar, warmup=True)
                last_processed[symbol] = bar_ts
                seeded += 1

            if seeded:
                log(
                    f"[{symbol}] Seeded {seeded} completed bars "
                    f"({bars[0]['timestamp']} -> {bars[-1]['timestamp']})"
                )
            else:
                log(f"[{symbol}] No completed bars available to seed")
        except Exception as e:
            log(f"[!] Warning seeding history for {symbol}: {e}")

    return last_processed


def run_trader(
    symbols: List[str],
    contract_mode: str = "itm",
    poll_interval: int = 15,
    paper: bool = True,
    dry_run: bool = False,
    log_file: str = "logs/live_trader.log",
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
        log(
            f"Alpaca Account Connected: {acc['account_number']} | "
            f"Cash: ${acc['cash']:,.2f} | Buying Power: ${acc['buying_power']:,.2f}"
        )

    engine = LiveTradingEngine(
        symbols=symbols,
        contract_mode=contract_mode,
        paper=paper,
        dry_run=dry_run,
        log_callback=log,
        stock_client=stock_client,
    )

    # Reconcile positions left open by a previous process before seeding so
    # the engine cannot open a second position while one is still held.
    if not dry_run:
        engine.reconcile_open_positions()

    current_et = now_et()
    last_processed_bar_ts = seed_session(
        engine, stock_client, symbols, current_et, log
    ) if stock_client else {s: None for s in symbols}

    log("Live Trading Engine initialized. Monitoring started...")

    heartbeat_counter = 0

    while RUNNING:
        try:
            current_et = now_et()
            now_naive = current_et.replace(tzinfo=None)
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

            # Ingest every completed bar since the last one we processed. This
            # prevents missed minutes (and missed stops) if a poll is late or
            # the process was asleep.
            if stock_client:
                session_start = datetime.datetime.combine(
                    current_et.date(), SESSION_START, tzinfo=ET_TZ
                )
                for s in symbols:
                    try:
                        last_ts = last_processed_bar_ts.get(s)
                        if current_et.time() < SESSION_START:
                            continue
                        if last_ts is None:
                            start = session_start
                        else:
                            start = max(
                                session_start,
                                (last_ts + pd.Timedelta(minutes=1)).to_pydatetime().replace(tzinfo=ET_TZ),
                            )

                        bars = fetch_bars(stock_client, s, start, current_et)
                        for bar in bars:
                            bar_ts = pd.Timestamp(bar["timestamp"])
                            if bar_ts + pd.Timedelta(minutes=1) > pd.Timestamp(now_naive):
                                continue  # incomplete bar
                            if last_processed_bar_ts.get(s) is not None and bar_ts <= last_processed_bar_ts[s]:
                                continue
                            # A delayed bar can still manage an open position
                            # (stops matter), but it must not create a new
                            # entry on a signal that is minutes old.
                            bar_age = pd.Timestamp(now_naive) - bar_ts
                            allow_entries = bar_age <= pd.Timedelta(minutes=2)
                            engine.on_new_bar(s, bar, allow_entries=allow_entries)
                            last_processed_bar_ts[s] = bar_ts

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
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=["QQQ", "AMD", "AAPL", "SPY", "TSLA", "NVDA", "GOOGL", "AMZN", "META", "ORCL", "MSFT"],
        help="Symbols to trade (default: original multi-asset list)",
    )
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
        log_file=args.log,
    )
