"""Live Status Monitor for Auto_Trader.
Continuously runs and updates every minute with real-time Alpaca account status,
market clock, open positions, background trader daemon heartbeat, and recent trade logs.
"""
import os
import sys
import time
import signal
import datetime
import argparse
from dotenv import load_dotenv

load_dotenv()

# Ensure utf-8 encoding on Windows terminal
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.execution.alpaca_executor import AlpacaOptionsExecutor
from src.execution.trade_logger import TradeLogger

RUNNING = True


def signal_handler(signum, frame):
    global RUNNING
    RUNNING = False
    print("\n\n[!] Live status monitor stopped by user. Goodbye!")
    sys.exit(0)


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def clear_screen():
    """Clears terminal screen cleanly."""
    os.system("cls" if os.name == "nt" else "clear")


def get_daemon_status(log_path: str = "logs/live_trader.log") -> dict:
    """Checks the recent heartbeat and active states of the live trader daemon."""
    if not os.path.exists(log_path):
        return {"status": "NOT_STARTED", "message": "No log file found. (Run 'start_trader.bat' to launch)"}

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if not lines:
            return {"status": "EMPTY", "message": "Log file is empty"}

        # Find latest heartbeat and recent lines
        latest_heartbeat = None
        recent_activity = []
        for line in reversed(lines):
            line_s = line.strip()
            if not line_s:
                continue
            if len(recent_activity) < 5 and "HEARTBEAT" not in line_s:
                recent_activity.insert(0, line_s)
            if not latest_heartbeat and "HEARTBEAT" in line_s:
                latest_heartbeat = line_s

        # Determine if daemon is currently active based on timestamp
        last_line = lines[-1].strip()
        last_ts_str = None
        if last_line.startswith("[") and "]" in last_line:
            last_ts_str = last_line[1:last_line.index("]")]

        is_active = False
        time_diff_str = "Unknown"
        if last_ts_str:
            try:
                last_dt = datetime.datetime.strptime(last_ts_str, "%Y-%m-%d %H:%M:%S")
                diff = (datetime.datetime.now() - last_dt).total_seconds()
                if diff <= 120:  # within 2 minutes
                    is_active = True
                    time_diff_str = f"{int(diff)}s ago"
                else:
                    time_diff_str = f"{int(diff // 60)}m ago"
            except Exception:
                pass

        return {
            "status": "ACTIVE" if is_active else "INACTIVE",
            "last_seen": time_diff_str,
            "latest_heartbeat": latest_heartbeat,
            "recent_activity": recent_activity
        }
    except Exception as e:
        return {"status": "ERROR", "message": str(e)}


def render_dashboard(executor: AlpacaOptionsExecutor, trade_logger: TradeLogger, refresh_interval: int):
    """Fetches real-time status and renders the dashboard to stdout."""
    now_local = datetime.datetime.now()
    now_et_str = now_local.strftime("%Y-%m-%d %H:%M:%S")

    # Fetch Alpaca account & clock
    acc = None
    clock = None
    positions = []
    error_msg = None

    try:
        acc = executor.get_account_summary()
        clock = executor.get_market_clock()
        positions = executor.get_open_positions()
    except Exception as e:
        error_msg = str(e)

    # Fetch Daemon & Trade logs
    daemon_info = get_daemon_status("logs/live_trader.log")
    today_stats = trade_logger.get_stats(today_only=True)
    all_stats = trade_logger.get_stats(today_only=False)
    recent_trades = trade_logger.get_recent_trades(limit=5)

    clear_screen()
    print("=" * 80)
    print(f"       📊 AUTO_TRADER LIVE MONITOR  |  {now_et_str} ET")
    print(f"              (Live Dashboard • Updates every {refresh_interval}s • Press Ctrl+C to Exit)")
    print("=" * 80)

    # 1. Broker & Account Status
    if acc:
        raw_status = str(acc.get("status", "")).replace("AccountStatus.", "")
        status_sym = "🟢" if "ACTIVE" in raw_status.upper() else "🟡"
        print(f"🏦 ALPACA ACCOUNT:      {acc['account_number']} ({raw_status} {status_sym})")
        print(f"   • Portfolio Value:  ${acc['portfolio_value']:>12,.2f}")
        print(f"   • Cash Balance:     ${acc['cash']:>12,.2f}")
        print(f"   • Buying Power:     ${acc['buying_power']:>12,.2f}")
    elif error_msg:
        print(f"🏦 ALPACA ACCOUNT:      ⚠️ Connection Error: {error_msg}")
    else:
        print("🏦 ALPACA ACCOUNT:      ⚠️ Unavailable")

    print("-" * 80)

    # 2. Market Clock
    if clock:
        mkt_status = "🟢 OPEN (Active Trading Session)" if clock["is_open"] else "🔴 CLOSED"
        next_event = f"Next Close: {clock['next_close']}" if clock["is_open"] else f"Next Open: {clock['next_open']}"
        print(f"⏰ MARKET STATUS:        {mkt_status}")
        print(f"   • {next_event}")
    print("-" * 80)

    # 3. Live Daemon Engine Status
    d_status = daemon_info.get("status", "UNKNOWN")
    if d_status == "ACTIVE":
        print(f"🤖 TRADER DAEMON:       🟢 ACTIVE & RUNNING (Heartbeat: {daemon_info.get('last_seen')})")
        if daemon_info.get("latest_heartbeat"):
            # Strip timestamp for cleaner display
            hb = daemon_info["latest_heartbeat"]
            if "HEARTBEAT" in hb:
                hb = hb[hb.index("HEARTBEAT"):]
            print(f"   • State: {hb}")
    elif d_status == "INACTIVE":
        print(f"🤖 TRADER DAEMON:       🟡 INACTIVE / PAUSED (Last seen: {daemon_info.get('last_seen')})")
        print("   • Launch daemon in background with: .\\start_trader.bat")
    else:
        print(f"🤖 TRADER DAEMON:       ⚪ {daemon_info.get('message', 'Not started')}")

    print("-" * 80)

    # 4. Open Positions
    print(f"📈 OPEN POSITIONS:      {len(positions)}")
    if positions:
        print(f"   {'Symbol':<22} | {'Qty':<4} | {'Avg Entry':<10} | {'Current':<10} | {'PnL ($)':<12} | {'PnL (%)':<8}")
        print("   " + "-" * 74)
        for p in positions:
            pnl_val = p.get("unrealized_pl", 0.0)
            pnl_pct = p.get("unrealized_plpc", 0.0) * 100.0
            pnl_str = f"+${pnl_val:.2f}" if pnl_val >= 0 else f"-${abs(pnl_val):.2f}"
            pct_str = f"+{pnl_pct:.1f}%" if pnl_pct >= 0 else f"{pnl_pct:.1f}%"
            sym = p.get("symbol", "")
            qty = p.get("qty", 0)
            avg = p.get("avg_entry_price", 0.0)
            cur = p.get("current_price", 0.0)
            print(f"   {sym:<22} | {qty:<4} | ${avg:>8.2f} | ${cur:>8.2f} | {pnl_str:>12} | {pct_str:>8}")
    else:
        print("   (No open positions currently in market)")

    print("-" * 80)

    # 5. Trade Performance & Journal Summary
    win_rate = today_stats["win_rate"]
    pnl_today = today_stats["total_pnl"]
    pnl_today_str = f"+${pnl_today:,.2f}" if pnl_today >= 0 else f"-${abs(pnl_today):,.2f}"
    all_pnl = all_stats["total_pnl"]
    all_pnl_str = f"+${all_pnl:,.2f}" if all_pnl >= 0 else f"-${abs(all_pnl):,.2f}"

    print(f"📋 TRADE JOURNAL SUMMARY (logs/trade_log.txt):")
    print(
        f"   • Today:  {today_stats['total_trades']} Closed Trades | "
        f"Wins: {today_stats['wins']} | Losses: {today_stats['losses']} | "
        f"Win Rate: {win_rate:.1f}% | Net P&L: {pnl_today_str}"
    )
    print(
        f"   • All-Time: {all_stats['total_trades']} Trades | "
        f"Wins: {all_stats['wins']} ({all_stats['win_rate']:.1f}%) | "
        f"Cumulative Net P&L: {all_pnl_str}"
    )

    if recent_trades:
        print("\n   Recent Trade Outcomes:")
        for t in recent_trades:
            res_icon = "WIN  ✅" if t.result == "WIN" else ("LOSS ❌" if t.result == "LOSS" else (t.result + " ⏳"))
            t_pnl = f"+${t.total_net_pnl:.2f}" if t.total_net_pnl >= 0 else f"-${abs(t.total_net_pnl):.2f}"
            entry_t = t.entry_time.split()[-1] if t.entry_time else "--:--"
            ret_pct = f"{t.return_pct:+.1f}%"
            print(
                f"   • [{entry_t}] {t.symbol:<4} {t.direction:<5} | "
                f"In: ${t.entry_underlying_price:>7.2f} -> Out: ${t.exit_underlying_price or 0.0:>7.2f} | "
                f"PnL: {t_pnl:>10} ({ret_pct:>6}) | {res_icon} | {t.exit_reason or 'ACTIVE'}"
            )
    else:
        print("   (No trades logged yet)")

    print("-" * 80)

    # 6. Recent Activity Log
    recent_activity = daemon_info.get("recent_activity", [])
    print("📜 RECENT LIVE TRADER ACTIVITY (logs/live_trader.log):")
    if recent_activity:
        for line in recent_activity:
            print(f"   {line}")
    else:
        print("   (No recent log entries)")

    print("=" * 80)
    print(f"⏱️  [LIVE MONITOR] Last updated: {now_local.strftime('%H:%M:%S')}. Next update in {refresh_interval}s. (Ctrl+C to Exit)\n")


def main():
    parser = argparse.ArgumentParser(description="Auto_Trader Live Real-Time Status Monitor")
    parser.add_argument("--interval", type=int, default=60, help="Refresh interval in seconds (default: 60)")
    parser.add_argument("--once", action="store_true", help="Print status once and exit (no live loop)")
    args = parser.parse_args()

    # Initialize executor and logger
    executor = AlpacaOptionsExecutor(paper=True)
    trade_logger = TradeLogger(log_dir="logs")

    if args.once:
        render_dashboard(executor, trade_logger, refresh_interval=args.interval)
        return

    while RUNNING:
        try:
            render_dashboard(executor, trade_logger, refresh_interval=args.interval)
            # Sleep in 1-second ticks for immediate response to Ctrl+C
            for _ in range(args.interval):
                if not RUNNING:
                    break
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n[!] Exiting live status monitor...")
            break
        except Exception as e:
            print(f"\n[!] Notice during refresh: {e}. Retrying in {args.interval}s...")
            for _ in range(args.interval):
                if not RUNNING:
                    break
                time.sleep(1)


if __name__ == "__main__":
    main()
