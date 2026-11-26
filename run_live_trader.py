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
import atexit
import datetime
import argparse
import subprocess
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv

try:
    import msvcrt
except ImportError:  # pragma: no cover - Windows production path
    msvcrt = None
try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX fallback
    fcntl = None

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Load .env from the project root, not from whatever directory the operator
# happened to be in when launching the script.
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from src.execution.live_engine import LiveTradingEngine
from src.execution.alpaca_executor import AlpacaOptionsExecutor
from src.data_feed.alpaca_feed import get_alpaca_clients, is_alpaca_configured

ET_TZ = ZoneInfo("America/New_York")
SESSION_START = datetime.time(4, 0)   # extended-hours level formation
RTH_OPEN = datetime.time(9, 30)
RTH_CLOSE = datetime.time(16, 0)

# Global flag for clean exit
RUNNING = True
_LOCK_HANDLE = None


def code_version() -> str:
    """Return the checked-out commit so the log proves which code is running."""
    try:
        return subprocess.check_output(
            ["git", "describe", "--always", "--dirty"],
            cwd=PROJECT_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def last_startup_line(log_file: str) -> str:
    """Return the most recent STARTUP line, if the log has one."""
    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            for line in reversed(f.readlines()[-500:]):
                if "STARTUP " in line:
                    return line.strip()
    except OSError:
        pass
    return ""


def acquire_instance_lock(log_file: str):
    """Hold an OS-level lock for the life of this process.

    Two daemons polling the same Alpaca account can both submit orders and
    corrupt the journal. The lock is released automatically by the OS even if
    the process is force-killed, so a stale lock cannot block tomorrow's run.
    """
    global _LOCK_HANDLE
    lock_path = os.path.join(os.path.dirname(log_file) or ".", "trader.lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fh.seek(0)
        if msvcrt is not None:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        other_pid = ""
        try:
            fh.seek(0)
            other_pid = fh.read().strip()
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass
        return False, other_pid
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    _LOCK_HANDLE = fh
    atexit.register(release_instance_lock)
    return True, str(os.getpid())


def release_instance_lock():
    global _LOCK_HANDLE
    if _LOCK_HANDLE is None:
        return
    try:
        _LOCK_HANDLE.seek(0)
        if msvcrt is not None:
            msvcrt.locking(_LOCK_HANDLE.fileno(), msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(_LOCK_HANDLE.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        _LOCK_HANDLE.close()
    except OSError:
        pass
    _LOCK_HANDLE = None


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


def previous_trading_day(day: datetime.date) -> datetime.date:
    """Previous weekday. Market holidays are handled by the empty-bar retry."""
    prev = day - datetime.timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= datetime.timedelta(days=1)
    return prev


def seed_prior_atr(
    engine: LiveTradingEngine,
    stock_client,
    symbol: str,
    current_date: datetime.date,
    log,
) -> None:
    """Seed the volatility unit from the last session that produced bars.

    VWAP/EMA stay current-session only. ATR is the one indicator that is
    deliberately seeded so the 09:45 entry does not size against the opening
    candle's range.
    """
    day = current_date
    for _ in range(3):
        day = previous_trading_day(day)
        start = datetime.datetime.combine(day, RTH_OPEN, tzinfo=ET_TZ)
        end = datetime.datetime.combine(day, RTH_CLOSE, tzinfo=ET_TZ)
        try:
            bars = fetch_bars(stock_client, symbol, start, end)
        except Exception as e:
            log(f"[{symbol}] ATR seed fetch failed for {day}: {e}")
            return
        if bars:
            engine.seed_atr(symbol, bars)
            log(
                f"[{symbol}] Seeded ATR from {day} "
                f"({len(bars)} 1m bars, {len(engine.atr_history.get(symbol, []))} 5m TRs)"
            )
            return
    log(f"[{symbol}] No prior-session bars found for ATR seed; using session ATR.")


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
            seed_prior_atr(engine, stock_client, symbol, current_et.date(), log)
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
    risk_budget: float = 200.0,
    max_contracts: int = 3,
    entry_start: datetime.time = datetime.time(9, 45),
    min_t1_r: float = 1.5,
    trim_fraction: float = 1.0 / 3.0,
    t2_min_r: float = 2.0,
    t2_max_r: float = 3.0,
    min_relative_volume: float = 1.0,
    max_entry_distance_atr: float = 0.5,
    max_gap_pct: float = 0.03,
    require_rejection_candle: bool = True,
    require_index_trend: bool = True,
    enable_near_retest: bool = True,
    near_retest_trigger_atr: float = 1.5,
    enable_continuation: bool = True,
    max_continuation_entry_atr: float = 1.0,
    continuation_stop_atr: float = 1.0,
    enable_t2_trail: bool = True,
    t2_trail_atr: float = 0.5,
    t2_trail_momentum_atr: float = 0.0,
    breakeven_at_r: float = 0.0,
    max_option_spread: float = 0.15,
    max_option_spread_pct: float = 0.0075,
    min_option_open_interest: int = 100,
):
    global RUNNING

    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    locked, other_pid = acquire_instance_lock(log_file)
    if not locked:
        print(
            "[!] Another Auto_Trader daemon is already running"
            f"{f' (PID {other_pid})' if other_pid else ''}. Exiting so two "
            "processes cannot trade the same account."
        )
        running = last_startup_line(log_file)
        if running:
            print(f"    Running daemon: {running}")
        else:
            print("    Running daemon version is unknown; stop it and restart to load the current code.")
        print("    Stop the existing daemon first, then run this command again.")
        return

    def log(msg: str):
        ts = now_et().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    version = code_version()
    print("\n" + "=" * 75)
    print("      AUTO_TRADER LIVE BACKGROUND OPTIONS DAEMON")
    print("=" * 75)
    print(f"Code Version:  {version}")
    print(f"Mode:          {'DRY RUN (Simulated)' if dry_run else ('ALPACA PAPER TRADING' if paper else 'LIVE BROKER')}")
    print(f"Symbols:       {symbols}")
    if contract_mode.lower() == "itm":
        mode_detail = "Deep ITM, delta ~0.80"
    elif contract_mode.lower() == "stock":
        mode_detail = "1DTE ATM options proxy (not shares)"
    else:
        mode_detail = "ATM options"
    print(f"Contract Mode: {contract_mode.upper()} ({mode_detail})")
    print(f"Poll Interval: {poll_interval}s")
    print(f"Entry Window:  {entry_start.strftime('%H:%M')}-11:00 ET")
    print(f"Risk Budget:   ${risk_budget:,.0f}/trade | Max Contracts: {max_contracts}")
    print(f"Targets:       T1 >= {min_t1_r:.1f}R | T2 {t2_min_r:.1f}-{t2_max_r:.1f}R | Trim {trim_fraction*100:.0f}%")
    print(f"Filters:       Gap max {max_gap_pct*100:.1f}% | RelVol {min_relative_volume:.1f}x | Rejection candle {require_rejection_candle} | Index trend {require_index_trend}")
    print(f"Near retest:   {'ON' if enable_near_retest else 'OFF'} (trigger {near_retest_trigger_atr:.1f} ATR)")
    print(f"Continuation:  {'ON' if enable_continuation else 'OFF'} (max chase {max_continuation_entry_atr:.1f} ATR, stop {continuation_stop_atr:.1f} ATR)")
    print(f"T2 trailing TP:{' ON' if enable_t2_trail else ' OFF'} (trail {t2_trail_atr:.2f} ATR, momentum {t2_trail_momentum_atr:.2f} ATR)")
    print(f"Option Costs:  max spread ${max_option_spread:.2f} / {max_option_spread_pct*100:.2f}% | min OI {min_option_open_interest}")
    print(f"Log Output:    {log_file}")
    print(f"Trade Journal: logs/trade_log.txt (JSON: logs/trades.json)")
    print("=" * 75 + "\n")

    log(
        "STARTUP "
        f"code={version} "
        f"mode={'dry-run' if dry_run else ('paper' if paper else 'live')} "
        f"symbols={','.join(symbols)} contract_mode={contract_mode} "
        f"risk_budget={risk_budget} max_contracts={max_contracts} "
        f"entry_start={entry_start.strftime('%H:%M')} min_t1_r={min_t1_r} "
        f"trim={trim_fraction:.4f} t2={t2_min_r}-{t2_max_r} "
        f"rel_vol={min_relative_volume} max_chase_atr={max_entry_distance_atr} "
        f"max_gap={max_gap_pct} "
        f"rejection_candle={require_rejection_candle} "
        f"index_trend={require_index_trend} "
        f"near_retest={enable_near_retest} near_trigger_atr={near_retest_trigger_atr} "
        f"continuation={enable_continuation} cont_chase_atr={max_continuation_entry_atr} "
        f"cont_stop_atr={continuation_stop_atr} "
        f"t2_trail={enable_t2_trail} t2_trail_atr={t2_trail_atr} "
        f"t2_trail_momentum_atr={t2_trail_momentum_atr} "
        f"breakeven_at_r={breakeven_at_r} "
        f"max_spread={max_option_spread}/{max_option_spread_pct} "
        f"min_oi={min_option_open_interest}"
    )

    if not dry_run and not is_alpaca_configured():
        print("[!] ERROR: Alpaca API credentials not configured in .env.")
        print("    Please check ALPACA_API_KEY and ALPACA_SECRET_KEY in .env.")
        return

    # Initialize Engine & Clients
    executor = (
        AlpacaOptionsExecutor(
            paper=paper,
            max_option_spread=max_option_spread,
            max_option_spread_pct=max_option_spread_pct,
            min_option_open_interest=min_option_open_interest,
        )
        if not dry_run
        else None
    )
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
        risk_budget=risk_budget,
        max_contracts=max_contracts,
        entry_start_time=entry_start,
        min_t1_r=min_t1_r,
        t1_trim_fraction=trim_fraction,
        t2_min_r=t2_min_r,
        t2_max_r=t2_max_r,
        require_rejection_candle=require_rejection_candle,
        min_relative_volume=min_relative_volume,
        max_entry_distance_atr=max_entry_distance_atr,
        max_gap_pct=max_gap_pct,
        require_index_trend=require_index_trend,
        enable_near_retest=enable_near_retest,
        near_retest_trigger_atr=near_retest_trigger_atr,
        enable_continuation=enable_continuation,
        max_continuation_entry_atr=max_continuation_entry_atr,
        continuation_stop_atr=continuation_stop_atr,
        enable_t2_trail=enable_t2_trail,
        t2_trail_atr=t2_trail_atr,
        t2_trail_momentum_atr=t2_trail_momentum_atr,
        breakeven_at_r=breakeven_at_r,
        max_option_spread=max_option_spread,
        max_option_spread_pct=max_option_spread_pct,
        min_option_open_interest=min_option_open_interest,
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
                log(f"HEARTBEAT [{status_str}] - States: {' | '.join(active_states)}")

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
        "--version",
        action="version",
        version=f"Auto_Trader {code_version()}",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=["QQQ", "AMD", "AAPL", "SPY", "TSLA", "NVDA", "GOOGL", "AMZN", "META", "ORCL", "MSFT"],
        help="Symbols to trade (default: original multi-asset list)",
    )
    parser.add_argument("--mode", type=str, default="itm", choices=["itm", "0dte", "1dte", "stock"], help="Contract mode")
    parser.add_argument("--poll-interval", type=int, default=15, help="Poll interval in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Simulate signals without placing real broker orders")
    parser.add_argument("--live", dest="paper", action="store_false", default=True, help="Trade on live funded account (Default: Paper)")
    parser.add_argument("--log", type=str, default="logs/live_trader.log", help="Log file path")
    parser.add_argument("--risk-budget", type=float, default=200.0, help="Dollar risk budget per trade (default: 200)")
    parser.add_argument("--max-contracts", type=int, default=3, help="Hard cap on contracts per trade (default: 3)")
    parser.add_argument("--entry-start", type=str, default="09:45", help="Earliest entry time ET, HH:MM (default: 09:45)")
    parser.add_argument("--min-t1-r", type=float, default=1.5, help="Skip setups whose T1 is closer than this many R (default: 1.5)")
    parser.add_argument("--trim-fraction", type=float, default=1.0 / 3.0, help="Fraction trimmed at T1 (default: 1/3)")
    parser.add_argument("--t2-min-r", type=float, default=2.0, help="Minimum T2 distance in R (default: 2.0)")
    parser.add_argument("--t2-max-r", type=float, default=3.0, help="Maximum T2 distance in R (default: 3.0)")
    parser.add_argument("--min-rel-volume", type=float, default=1.0, help="Confirmation relative-volume minimum (default: 1.0 = average)")
    parser.add_argument("--max-entry-distance-atr", type=float, default=0.5, help="Do not chase beyond this many ATR from the level (default: 0.5)")
    parser.add_argument("--max-gap-pct", type=float, default=0.03, help="Skip the day only when the open gaps more than this fraction from prior close (default: 0.03 = 3%%)")
    parser.add_argument("--no-rejection-candle", dest="require_rejection_candle", action="store_false", default=True, help="Disable the close-in-third candle quality filter")
    parser.add_argument("--no-index-trend", dest="require_index_trend", action="store_false", default=True, help="Disable the QQQ/SPY trend filter")
    parser.add_argument("--no-near-retest", dest="enable_near_retest", action="store_false", default=True, help="Disable the nearer VWAP/EMA/opening-range retest mode for extended confirmations")
    parser.add_argument("--near-retest-trigger-atr", type=float, default=1.5, help="Only use a nearer retest level when the confirmation is at least this many ATR beyond the premarket level (default: 1.5)")
    parser.add_argument("--no-continuation", dest="enable_continuation", action="store_false", default=True, help="Disable the trend-day continuation entry")
    parser.add_argument("--max-continuation-entry-atr", type=float, default=1.0, help="Max distance beyond the confirmation high/low for a continuation entry, in ATR (default: 1.0)")
    parser.add_argument("--continuation-stop-atr", type=float, default=1.0, help="Volatility stop for continuation entries, in ATR (default: 1.0)")
    parser.add_argument("--no-t2-trail", dest="enable_t2_trail", action="store_false", default=True, help="Disable the trailing take-profit after T2 is hit with momentum")
    parser.add_argument("--t2-trail-atr", type=float, default=0.5, help="Trailing take-profit distance from the best print after T2, in ATR (default: 0.5)")
    parser.add_argument("--t2-trail-momentum-atr", type=float, default=0.0, help="Require the T2 bar close to exceed the target by this many ATR before trailing (default: 0.0)")
    parser.add_argument("--breakeven-at-r", type=float, default=0.0, help="Move the stop to entry once the trade is this many R in favour before T1; exits on a 1m close back through entry (default: 0 = off)")
    parser.add_argument("--max-option-spread", type=float, default=0.15, help="Max absolute option bid/ask spread in dollars (default: 0.15)")
    parser.add_argument("--max-option-spread-pct", type=float, default=0.0075, help="Max option spread as a fraction of mid (default: 0.0075 = 0.75%%)")
    parser.add_argument("--min-option-oi", type=int, default=100, help="Minimum option open interest (default: 100)")

    args = parser.parse_args()

    # All logs and journals are project-relative. Running from another folder
    # should still use this repo's code, .env, and logs.
    os.chdir(PROJECT_ROOT)

    try:
        entry_start = datetime.datetime.strptime(args.entry_start, "%H:%M").time()
    except ValueError:
        parser.error("--entry-start must be HH:MM, e.g. 09:45")

    run_trader(
        symbols=args.symbols,
        contract_mode=args.mode,
        poll_interval=args.poll_interval,
        paper=args.paper,
        dry_run=args.dry_run,
        log_file=args.log,
        risk_budget=args.risk_budget,
        max_contracts=args.max_contracts,
        entry_start=entry_start,
        min_t1_r=args.min_t1_r,
        trim_fraction=args.trim_fraction,
        t2_min_r=args.t2_min_r,
        t2_max_r=args.t2_max_r,
        min_relative_volume=args.min_rel_volume,
        max_entry_distance_atr=args.max_entry_distance_atr,
        max_gap_pct=args.max_gap_pct,
        require_rejection_candle=args.require_rejection_candle,
        require_index_trend=args.require_index_trend,
        enable_near_retest=args.enable_near_retest,
        near_retest_trigger_atr=args.near_retest_trigger_atr,
        enable_continuation=args.enable_continuation,
        max_continuation_entry_atr=args.max_continuation_entry_atr,
        continuation_stop_atr=args.continuation_stop_atr,
        enable_t2_trail=args.enable_t2_trail,
        t2_trail_atr=args.t2_trail_atr,
        t2_trail_momentum_atr=args.t2_trail_momentum_atr,
        breakeven_at_r=args.breakeven_at_r,
        max_option_spread=args.max_option_spread,
        max_option_spread_pct=args.max_option_spread_pct,
        min_option_open_interest=args.min_option_oi,
    )
