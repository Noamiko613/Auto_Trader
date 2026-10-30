"""Live status monitor for Auto_Trader.

Refreshes every 15 seconds by default and shows the broker account, market
clock, daemon heartbeat, the code/config the daemon actually loaded, open
positions, and the trade journal. The monitor uses the project-root .env and
logs regardless of the directory it is launched from.
"""
import os
import sys
import re
import time
import signal
import datetime
import argparse
import subprocess
from collections import deque
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Always read this repo's .env, not a .env in the current working directory.
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

# Ensure utf-8 output on Windows terminals.
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from src.execution.alpaca_executor import AlpacaOptionsExecutor
from src.execution.trade_logger import TradeLogger

ET_TZ = ZoneInfo("America/New_York")
LOG_PATH = os.path.join(PROJECT_ROOT, "logs", "live_trader.log")
TRADES_DIR = os.path.join(PROJECT_ROOT, "logs")
TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s?(.*)$")

RUNNING = True


def now_et() -> datetime.datetime:
    return datetime.datetime.now(ET_TZ)


def signal_handler(signum, frame):
    global RUNNING
    RUNNING = False


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def clear_screen():
    """Clears terminal screen cleanly."""
    os.system("cls" if os.name == "nt" else "clear")


def tail_lines(path: str, max_lines: int = 10000):
    """Return the last max_lines lines without loading a huge log forever.

    The window must be large enough to still contain the latest STARTUP line
    after a multi-day run. At one heartbeat per minute, 10k lines covers about
    a week of normal operation.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return list(deque(f, maxlen=max_lines))
    except OSError:
        return []


def parse_log_line(line: str):
    match = TS_RE.match(line.strip())
    if not match:
        return None, line.strip()
    try:
        return datetime.datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"), match.group(2)
    except ValueError:
        return None, line.strip()


def get_daemon_status(log_path: str = LOG_PATH) -> dict:
    """Read the daemon log and report its real heartbeat and loaded code."""
    if not os.path.exists(log_path):
        return {
            "status": "NOT_STARTED",
            "message": "No log file found. Run start_trader.bat first.",
            "recent_activity": [],
        }

    lines = tail_lines(log_path)
    if not lines:
        return {"status": "EMPTY", "message": "Log file is empty", "recent_activity": []}

    latest_dt = None
    heartbeat = None
    startup = None
    recent_activity = []

    # Walk backwards from the newest line. Stop at the most recent STARTUP so
    # a heartbeat from a previous process is never shown as the current state.
    for line in reversed(lines):
        dt, text = parse_log_line(line)
        if dt is not None and latest_dt is None:
            latest_dt = dt
        if text.startswith("HEARTBEAT") and heartbeat is None:
            heartbeat = text
        if "STARTUP " in text and startup is None:
            startup = text
            break
        if len(recent_activity) < 5 and "HEARTBEAT" not in text:
            recent_activity.insert(0, text)

    if latest_dt is None:
        try:
            latest_dt = datetime.datetime.fromtimestamp(os.path.getmtime(log_path))
        except OSError:
            latest_dt = None

    is_active = False
    time_diff_str = "Unknown"
    if latest_dt is not None:
        diff = (now_et().replace(tzinfo=None) - latest_dt).total_seconds()
        if diff <= 120:
            is_active = True
            time_diff_str = f"{int(diff)}s ago"
        elif diff < 3600:
            time_diff_str = f"{int(diff // 60)}m ago"
        else:
            time_diff_str = f"{diff / 3600.0:.1f}h ago"

    code = ""
    config = {}
    if startup:
        code_match = re.search(r"\bcode=(\S+)", startup)
        if code_match:
            code = code_match.group(1)
        config = dict(re.findall(r"(\w+)=([^\s]+)", startup))

    return {
        "status": "ACTIVE" if is_active else "INACTIVE",
        "last_seen": time_diff_str,
        "latest_heartbeat": heartbeat,
        "recent_activity": recent_activity,
        "startup": startup or "",
        "code": code,
        "config": config,
    }


def workspace_code() -> str:
    """The commit currently checked out in this folder."""
    try:
        return subprocess.check_output(
            ["git", "describe", "--always", "--dirty"],
            cwd=PROJECT_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def code_state(running_code: str, current_code: str) -> str:
    """Compare the daemon's code with the workspace, ignoring docs-only commits."""
    if not running_code:
        return "UNKNOWN (no STARTUP line; restart the daemon)"
    if running_code == current_code:
        return "MATCH"
    base = re.sub(r"-dirty$", "", running_code)
    try:
        changed = subprocess.check_output(
            ["git", "diff", "--name-only", base, "HEAD", "--", "run_live_trader.py", "src"],
            cwd=PROJECT_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if not changed:
            return "MATCH (execution code unchanged)"
    except Exception:
        pass
    return f"STALE (workspace={current_code}; restart the daemon)"


def fmt_dt(value) -> str:
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(ET_TZ)
        return value.strftime("%Y-%m-%d %H:%M ET")
    return str(value)


def fmt_money(value: float) -> str:
    return f"+${value:,.2f}" if value >= 0 else f"-${abs(value):,.2f}"


def fmt_pct(value) -> str:
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return str(value)


def render_dashboard(
    executor: AlpacaOptionsExecutor,
    trade_logger: TradeLogger,
    refresh_interval: int,
    paper: bool,
):
    """Fetch live status and render one dashboard frame."""
    now = now_et()
    mode = "PAPER" if paper else "LIVE"

    acc = None
    acc_error = None
    clock = None
    clock_error = None
    positions = []
    position_error = None

    try:
        acc = executor.get_account_summary()
    except Exception as e:
        acc_error = str(e)
    try:
        clock = executor.get_market_clock()
    except Exception as e:
        clock_error = str(e)
    try:
        positions = executor.get_open_positions()
    except Exception as e:
        position_error = str(e)

    daemon = get_daemon_status()
    today_stats = trade_logger.get_stats(today_only=True)
    all_stats = trade_logger.get_stats(today_only=False)
    recent_trades = trade_logger.get_recent_trades(limit=5)

    clear_screen()
    print("=" * 82)
    print("                     AUTO_TRADER LIVE MONITOR")
    print(
        f" {now.strftime('%Y-%m-%d %H:%M:%S')} ET | {mode} | "
        f"refresh {refresh_interval}s | Ctrl+C to exit"
    )
    print("=" * 82)

    # 1. Broker account
    if acc:
        raw_status = str(acc.get("status", "")).replace("AccountStatus.", "")
        status = "ACTIVE" if "ACTIVE" in raw_status.upper() else raw_status
        print(f" ALPACA ACCOUNT ({mode}): {acc['account_number']}  [{status}]")
        print(f"   Portfolio Value:   ${acc['portfolio_value']:>12,.2f}")
        print(f"   Cash:              ${acc['cash']:>12,.2f}")
        print(f"   Buying Power:      ${acc['buying_power']:>12,.2f}")
        if acc.get("options_buying_power"):
            print(f"   Options Buying:    ${acc['options_buying_power']:>12,.2f}")
    else:
        print(f" ALPACA ACCOUNT ({mode}): ERROR - {acc_error or 'unavailable'}")

    # 2. Market clock
    print("-" * 82)
    if clock:
        is_open = bool(clock.get("is_open"))
        next_value = clock.get("next_close") if is_open else clock.get("next_open")
        next_label = "next close" if is_open else "next open"
        print(f" MARKET: {'OPEN' if is_open else 'CLOSED'} | {next_label}: {fmt_dt(next_value)}")
    else:
        print(f" MARKET: unavailable ({clock_error or 'no clock data'})")

    # 3. Daemon and actual loaded code
    print("-" * 82)
    d_status = daemon.get("status", "UNKNOWN")
    if d_status == "ACTIVE":
        print(f" DAEMON: ACTIVE | last log {daemon.get('last_seen')}")
        running_code = daemon.get("code", "")
        current_code = workspace_code()
        print(f"   Running code: {running_code or 'unknown'}")
        print(f"   Workspace:    {current_code} | {code_state(running_code, current_code)}")
        cfg = daemon.get("config", {})
        if cfg:
            print(
                f"   Risk: ${cfg.get('risk_budget', '?')}/trade | "
                f"max {cfg.get('max_contracts', '?')} contracts | "
                f"entries {cfg.get('entry_start', '?')}-11:00 ET"
            )
            print(
                f"   Targets: T1 >= {cfg.get('min_t1_r', '?')}R | "
                f"T2 {cfg.get('t2', '?')}R | trim {cfg.get('trim', '?')}"
            )
            print(
                f"   Filters: gap {fmt_pct(cfg.get('max_gap', '?'))} | "
                f"relvol {cfg.get('rel_vol', '?')}x | "
                f"rejection={cfg.get('rejection_candle', '?')} | "
                f"index_trend={cfg.get('index_trend', '?')}"
            )
            print(
                f"   Costs: spread {cfg.get('max_spread', '?')} | "
                f"min OI {cfg.get('min_oi', '?')}"
            )
        if daemon.get("latest_heartbeat"):
            hb = daemon["latest_heartbeat"]
            print(f"   State: {hb[hb.index('HEARTBEAT'):] if 'HEARTBEAT' in hb else hb}")
        else:
            print("   State: warming up / waiting for first heartbeat")
    elif d_status == "INACTIVE":
        print(f" DAEMON: INACTIVE | last log {daemon.get('last_seen')}")
        print("   Start it with: start_trader.bat")
    else:
        print(f" DAEMON: {daemon.get('message', d_status)}")

    # 4. Open positions
    print("-" * 82)
    print(f" OPEN POSITIONS: {len(positions)}")
    if position_error:
        print(f"   Position lookup error: {position_error}")
    elif positions:
        print(
            f"   {'Symbol':<22} {'Qty':>4} {'Avg':>9} {'Last':>9} "
            f"{'MktVal':>11} {'PnL $':>10} {'PnL %':>7}"
        )
        print("   " + "-" * 78)
        for p in positions:
            pnl_val = float(p.get("unrealized_pl", 0.0))
            pnl_pct = float(p.get("unrealized_plpc", 0.0)) * 100.0
            print(
                f"   {p.get('symbol', ''):<22} {int(p.get('qty', 0)):>4} "
                f"${float(p.get('avg_entry_price', 0.0)):>8.2f} "
                f"${float(p.get('current_price', 0.0)):>8.2f} "
                f"${float(p.get('market_value', 0.0)):>10,.2f} "
                f"{fmt_money(pnl_val):>10} {pnl_pct:>+6.1f}%"
            )
    else:
        print("   (No open positions)")

    # 5. Journal summary
    print("-" * 82)
    print(" TRADE JOURNAL (logged trades only; broker equity is authoritative)")
    for label, stats in (("Today", today_stats), ("All-time", all_stats)):
        pf = "inf" if stats["profit_factor"] >= 999 else f"{stats['profit_factor']:.2f}"
        print(
            f"   {label:<8}: {stats['total_trades']} closed | "
            f"W {stats['wins']} / L {stats['losses']} / BE {stats.get('breakeven', 0)} | "
            f"WR {stats['win_rate']:.1f}% | Net {fmt_money(stats['total_pnl'])} | "
            f"PF {pf} | Avg {fmt_money(stats['avg_trade'])}"
        )
    print(f"   Open journal trades: {all_stats['open']}")

    # 6. Recent trades
    print("-" * 82)
    print(" RECENT TRADES")
    if recent_trades:
        for t in recent_trades:
            timestamp = (t.exit_time or t.entry_time or "")[:16]
            entry = float(t.entry_underlying_price or 0.0)
            exit_value = t.exit_underlying_price
            exit_text = f"{float(exit_value):.2f}" if exit_value else "--"
            pnl = float(t.total_net_pnl or 0.0)
            ret = f"{t.return_pct:+.1f}%" if t.status == "CLOSED" else "--"
            if getattr(t, "planned_risk_dollars", 0.0) > 0:
                r_text = f"{t.r_multiple:+.2f}R"
            else:
                r_text = "R n/a"
            print(
                f"   {timestamp} {t.symbol:<5} {t.direction:<5} "
                f"In {entry:>8.2f} -> {exit_text:>8} | "
                f"{fmt_money(pnl):>10} ({ret:>6}) | {r_text:>6} | "
                f"{t.exit_reason or 'OPEN'}"
            )
            if getattr(t, "mfe_points", 0.0) or getattr(t, "mae_points", 0.0):
                print(
                    f"        MFE {t.mfe_points:+.2f} / MAE {t.mae_points:+.2f} pts | "
                    f"{t.initial_contracts}x {t.contract_symbol}"
                )
    else:
        print("   (No trades logged yet)")

    # 7. Recent daemon activity
    print("-" * 82)
    print(" RECENT DAEMON ACTIVITY")
    activity = daemon.get("recent_activity", [])
    if activity:
        for line in activity:
            print(f"   {line}")
    else:
        print("   (No recent log entries)")

    print("=" * 82)
    print(
        f" Last updated {now.strftime('%H:%M:%S')} ET | "
        f"next refresh in ~{refresh_interval}s | Ctrl+C to exit"
    )


def main():
    parser = argparse.ArgumentParser(description="Auto_Trader live status monitor")
    parser.add_argument(
        "--interval",
        type=int,
        default=15,
        help="Refresh interval in seconds (default: 15)",
    )
    parser.add_argument("--once", action="store_true", help="Print status once and exit")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Show the live account instead of the .env ALPACA_PAPER setting",
    )
    args = parser.parse_args()

    if args.interval < 1:
        parser.error("--interval must be at least 1 second")

    env_paper = os.getenv("ALPACA_PAPER", "true").strip().lower() in ("1", "true", "yes")
    paper = False if args.live else env_paper

    executor = AlpacaOptionsExecutor(paper=paper)
    trade_logger = TradeLogger(log_dir=TRADES_DIR)

    if args.once:
        render_dashboard(executor, trade_logger, args.interval, paper)
        return

    while RUNNING:
        started = time.monotonic()
        try:
            render_dashboard(executor, trade_logger, args.interval, paper)
        except Exception as e:
            print(f"\n[!] Refresh error: {e}")

        # Keep a true 15-second cadence even if the API calls take a moment.
        remaining = max(0.0, args.interval - (time.monotonic() - started))
        while remaining > 0 and RUNNING:
            time.sleep(min(1.0, remaining))
            remaining -= 1.0


if __name__ == "__main__":
    main()
