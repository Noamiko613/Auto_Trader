"""Webull futures bot: noise-area intraday momentum on CME micro futures.

    python run_futures_trader.py --probe            # raw Webull payloads, no orders
    python run_futures_trader.py                    # PAPER (default): real data, simulated fills
    python run_futures_trader.py --live             # LIVE orders on WEBULL_ACCOUNT_ID

It runs until stopped: Ctrl+C, closing the window, or stop_trader.bat (which
creates logs/STOP). Outside the session (nights, weekends, market holidays)
it makes no Webull calls and only writes a heartbeat every 5 minutes.

Paper mode keeps a simulated account in logs/paper_account.json (balance,
fees, open position) that survives restarts. --paper-equity sets the starting
balance of a new account; --paper-reset starts over.

Default data setup (free): signals from QQQ 1m bars via Webull's free "Nasdaq
Basic Non-Display" OpenAPI permission; MNQ traded with MARKET orders. With
Webull's paid "CME Non-Display" data, ``--signal none`` runs on MNQ's own bars
and uses the MNQ order book for entries.

Environment (.env in the project root):
    WEBULL_APP_KEY, WEBULL_APP_SECRET, WEBULL_ACCOUNT_ID
    WEBULL_REGION_ID=us        WEBULL_ENVIRONMENT=prod|uat
    WEBULL_TOKEN_DIR=...       (optional; where the SDK keeps its 2FA token)
    WEBULL_BAR_TIME=start|end  (how Webull stamps 1m bars; verify with --probe)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from src.futures.broker import PaperBroker, StockBars, WebullBroker  # noqa: E402
from src.futures.engine import EngineConfig, FuturesEngine  # noqa: E402
from src.futures.instruments import SPECS, front_month, session_close  # noqa: E402

EXIT_CONFIG = 2      # bad flags / .env: the launcher does not restart
EXIT_LOCKED = 3      # another bot already running: the launcher does not restart
from src.futures.noise_area import NoiseAreaParams  # noqa: E402
from src.futures.orderbook import ExecutionParams  # noqa: E402

ET = ZoneInfo("America/New_York")
LOG_DIR = ROOT / "logs"


class ETFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return dt.datetime.fromtimestamp(record.created, ET).strftime("%Y-%m-%d %H:%M:%S ET")


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    fmt = ETFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(LOG_DIR / "futures_trader.log", encoding="utf-8")):
        h.setFormatter(fmt)
        root.addHandler(h)


def git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return "unknown"


def load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass


def acquire_lock():
    """Hold logs/futures_trader.lock for the life of the process (OS releases it on crash)."""
    LOG_DIR.mkdir(exist_ok=True)
    fh = open(LOG_DIR / "futures_trader.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another futures trader is already running (logs/futures_trader.lock). Exiting.")
        sys.exit(EXIT_LOCKED)
    return fh


def die(msg: str) -> None:
    print(msg, file=sys.stderr)
    sys.exit(EXIT_CONFIG)


def keep_awake() -> None:
    """Stop Windows from sleeping while the bot runs (the display may still turn off)."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # CONTINUOUS|SYSTEM_REQUIRED
        except Exception:
            pass


STOP_FILE = LOG_DIR / "STOP"


def nap(seconds: float) -> bool:
    """Sleep in short slices; True if logs/STOP appeared (stop requested)."""
    end = time.time() + seconds
    while True:
        if STOP_FILE.exists():
            return True
        left = end - time.time()
        if left <= 0:
            return False
        time.sleep(min(5.0, left))


def make_webull() -> WebullBroker:
    missing = [k for k in ("WEBULL_APP_KEY", "WEBULL_APP_SECRET", "WEBULL_ACCOUNT_ID") if not os.environ.get(k)]
    if missing:
        die(f"Missing {', '.join(missing)} in .env")
    return WebullBroker(
        os.environ["WEBULL_APP_KEY"], os.environ["WEBULL_APP_SECRET"], os.environ["WEBULL_ACCOUNT_ID"],
        region=os.environ.get("WEBULL_REGION_ID", "us"),
        environment=os.environ.get("WEBULL_ENVIRONMENT", "prod"),
        token_dir=os.environ.get("WEBULL_TOKEN_DIR") or None,
        bar_time_is_end=os.environ.get("WEBULL_BAR_TIME", "start").lower() == "end",
    )


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="MNQ", choices=sorted(SPECS))
    ap.add_argument("--contract", help="override the front-month contract, e.g. MNQZ6")
    ap.add_argument("--signal", default="QQQ",
                    help="symbol whose 1m bars drive the strategy (default QQQ, free data); "
                         "'none' = the futures contract's own bars + order book (paid CME data)")
    ap.add_argument("--signal-ratio", type=float, default=41.0,
                    help="contract price / signal price, used only for sizing and dry-run fills (NQ/QQQ ~ 41)")
    ap.add_argument("--live", action="store_true", help="send REAL orders (default is paper trading)")
    ap.add_argument("--dry-run", "--paper", dest="dry_run", action="store_true",
                    help="paper trading (the default; kept for old commands)")
    ap.add_argument("--paper-equity", type=float, default=None,
                    help="starting balance of a NEW paper account (default $25,000)")
    ap.add_argument("--paper-reset", action="store_true", help="start a new paper account at --paper-equity")
    ap.add_argument("--fee-per-side", type=float, default=0.62,
                    help="est. commission+exchange fees per contract per side (backtest uses 0.62)")
    ap.add_argument("--probe", action="store_true", help="print raw Webull payloads and exit")
    ap.add_argument("--allow-unvalidated", action="store_true",
                    help="permit roots that failed the backtest (MGC, MCL)")
    ap.add_argument("--max-contracts", type=int, default=1)
    ap.add_argument("--sizing", default="fixed", choices=["fixed", "voltarget"],
                    help="fixed = --max-contracts (capped at --max-leverage x equity); voltarget = paper sizing")
    ap.add_argument("--target-vol", type=float, default=0.02, help="daily vol target for --sizing voltarget")
    ap.add_argument("--max-leverage", type=float, default=4.0)
    ap.add_argument("--lookback", type=int, default=14)
    ap.add_argument("--check-every", type=int, default=30, help="minutes between decisions")
    ap.add_argument("--disaster-stop-pct", type=float, default=0.015)
    ap.add_argument("--max-daily-loss-pct", type=float, default=0.03)
    ap.add_argument("--max-spread-ticks", type=float, default=2.0)
    ap.add_argument("--passive-imbalance", type=float, default=0.3)
    ap.add_argument("--version", action="store_true")
    return ap.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    if args.version:
        print(git_commit())
        return
    if args.live and args.dry_run:
        die("Choose one: --live (real orders) or --dry-run/--paper (simulated).")
    paper = not args.live
    load_env()
    spec = SPECS[args.root]
    if not spec.validated and not args.allow_unvalidated:
        die(f"{args.root} is not validated: {spec.note}\nPass --allow-unvalidated to trade it anyway.")
    signal = None if args.signal.lower() == "none" else args.signal.upper()
    if signal and spec.root != "MNQ":
        die(f"--signal {signal} only proxies MNQ (Nasdaq-100); use --signal none for {spec.root}")
    today = dt.datetime.now(ET).date()
    symbol = args.contract or front_month(spec.root, today)

    if args.probe:
        wb = make_webull()
        print(json.dumps(wb.probe(spec.root, symbol, signal), indent=2, default=str)[:30000])
        print(f"\nExpected front month for {today}: {symbol}. Check that it appears under 'contracts'.\n"
              f"Signal bars: one of the signal_bars_last5_* entries must hold {signal} bars; compare its\n"
              "last bar 'time' with local_time_et to set WEBULL_BAR_TIME (start or end).\n"
              "Futures bars/depth/ticks errors are expected without the paid CME Non-Display data.")
        return

    setup_logging()
    lock = acquire_lock()  # noqa: F841 - held for process lifetime
    STOP_FILE.unlink(missing_ok=True)
    keep_awake()
    log = logging.getLogger("futures")
    if not paper:
        acct = os.environ.get("WEBULL_ACCOUNT_ID", "")
        log.warning("LIVE MODE: real MNQ orders will be sent to account ...%s", acct[-4:])
    try:
        run(args, spec, signal, paper, log)
    except KeyboardInterrupt:
        log.info("STOPPED by Ctrl+C")
    sys.exit(0)


def connect(log) -> WebullBroker:
    """Log in to Webull, retrying (network down at boot, Webull maintenance)."""
    wait = 30
    while True:
        try:
            return make_webull()
        except SystemExit:
            raise
        except Exception as exc:
            log.error("Webull login failed (%s); retrying in %ds", exc, wait)
            if nap(wait):
                raise KeyboardInterrupt
            wait = min(wait * 2, 600)


def run(args, spec, signal, paper: bool, log) -> None:
    today = dt.datetime.now(ET).date()
    symbol = args.contract or front_month(spec.root, today)
    wb = connect(log)
    data = StockBars(wb, spec.session_open, spec.session_close) if signal else wb
    if paper:
        price_fn = None
        if signal:
            def price_fn():
                now = dt.datetime.now(ET).replace(tzinfo=None)
                recent = data.bars(signal, now - dt.timedelta(minutes=10), now)
                if not recent:
                    raise RuntimeError(f"no recent {signal} bar for a paper fill")
                return spec.round_to_tick(recent[-1].close * args.signal_ratio)
        start = args.paper_equity if args.paper_equity is not None else 25_000.0
        broker = PaperBroker(wb, spec.point_value, start, price_fn=price_fn,
                             slippage=spec.tick_size, fee_per_side=args.fee_per_side,
                             state_path=LOG_DIR / "paper_account.json", reset=args.paper_reset)
        log.info("PAPER ACCOUNT balance=%.2f start=%.2f net=%.2f fees=%.2f since=%s%s", broker.equity(),
                 broker.start_balance, broker.equity() - broker.start_balance, broker.fees_paid,
                 broker.created, " (new)" if args.paper_reset else "")
        if args.paper_equity is not None and not args.paper_reset \
                and abs(broker.start_balance - args.paper_equity) > 0.005:
            log.warning("kept the existing paper account (started at $%.2f); add --paper-reset to "
                        "start over at $%.2f", broker.start_balance, args.paper_equity)
    else:
        broker = wb
    params = NoiseAreaParams(lookback=args.lookback, check_every=args.check_every,
                             disaster_stop_pct=args.disaster_stop_pct, sizing=args.sizing,
                             target_daily_vol=args.target_vol, max_leverage=args.max_leverage)
    execp = ExecutionParams(max_spread_ticks=args.max_spread_ticks, passive_imbalance=args.passive_imbalance)
    cfg = EngineConfig(spec=spec, symbol=args.contract, signal_symbol=signal,
                       signal_to_contract=args.signal_ratio if signal else 1.0,
                       params=params, execution=execp,
                       max_contracts=args.max_contracts, max_daily_loss_pct=args.max_daily_loss_pct,
                       log_dir=LOG_DIR, fee_per_side=args.fee_per_side, mode="PAPER" if paper else "LIVE")
    log.info("STARTUP code=%s mode=%s root=%s contract=%s signal=%s orders=%s session=%s-%s params=%s exec=%s "
             "max_contracts=%d fee_per_side=%.2f env=%s", git_commit(), "PAPER" if paper else "LIVE", spec.root,
             symbol, signal or "contract", "MARKET" if signal else "book-aware LIMIT",
             spec.session_open, session_close(spec, today), params, execp, args.max_contracts,
             args.fee_per_side, os.environ.get("WEBULL_ENVIRONMENT", "prod"))
    engine = FuturesEngine(broker, cfg, data=data)
    last_beat = 0.0
    while True:
        try:
            engine.step()
        except Exception:
            log.exception("step failed; retrying next poll")
        now = dt.datetime.now(ET).replace(tzinfo=None)
        wake = engine.next_wake(now)
        if time.time() - last_beat > 300:
            s = engine.session
            log.info("HEARTBEAT state=%s day=%s contract=%s position=%s trade=%s realized=$%.2f done=%s%s%s",
                     f"IDLE next={wake:%Y-%m-%dT%H:%M}" if wake else "ACTIVE",
                     engine.day, engine.symbol, s.position if s else None,
                     bool(engine.trade), engine.realized_today, engine.done_for_day,
                     f" idle={engine.idle_reason.replace(' ', '_')}" if engine.idle_reason else "",
                     f" no_trade={engine.no_trade_reason}" if engine.no_trade_reason else "")
            last_beat = time.time()
        if wake:   # nothing to do until `wake`: no market-data requests meanwhile
            pause = min(300.0, max(5.0, (wake - now).total_seconds()))
        else:      # wake ~2-3s after each minute, when the 1m bar is complete
            pause = max(1.0, 62 - now.second) if now.second > 3 else 3.0
        if nap(pause):
            STOP_FILE.unlink(missing_ok=True)
            log.info("STOPPED by stop_trader.bat (logs/STOP)%s",
                     " -- a position is still open, check Webull" if engine.trade else "")
            return


if __name__ == "__main__":
    main()
