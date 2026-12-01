"""Webull futures bot: noise-area intraday momentum on CME micro futures.

    python run_futures_trader.py --probe            # raw Webull payloads, no orders
    python run_futures_trader.py --dry-run          # real Webull data, simulated fills
    python run_futures_trader.py                    # live orders on WEBULL_ACCOUNT_ID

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

from src.futures.broker import PaperBroker, WebullBroker  # noqa: E402
from src.futures.engine import EngineConfig, FuturesEngine  # noqa: E402
from src.futures.instruments import SPECS, front_month, session_close  # noqa: E402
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
        sys.exit(1)
    return fh


def make_webull() -> WebullBroker:
    missing = [k for k in ("WEBULL_APP_KEY", "WEBULL_APP_SECRET", "WEBULL_ACCOUNT_ID") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing {', '.join(missing)} in .env")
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
    ap.add_argument("--dry-run", action="store_true", help="Webull data, simulated fills, no orders")
    ap.add_argument("--paper-equity", type=float, default=50_000.0)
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
    load_env()
    spec = SPECS[args.root]
    if not spec.validated and not args.allow_unvalidated:
        sys.exit(f"{args.root} is not validated: {spec.note}\nPass --allow-unvalidated to trade it anyway.")
    today = dt.datetime.now(ET).date()
    symbol = args.contract or front_month(spec.root, today)

    if args.probe:
        wb = make_webull()
        print(json.dumps(wb.probe(spec.root, symbol), indent=2, default=str)[:20000])
        print(f"\nExpected front month for {today}: {symbol}. Check that it appears under 'contracts',\n"
              "and compare the last bar 'time' in 'bars_last5' with local_time_et to set WEBULL_BAR_TIME.")
        return

    setup_logging()
    lock = acquire_lock()  # noqa: F841 - held for process lifetime
    wb = make_webull()
    broker = PaperBroker(wb, spec.point_value, args.paper_equity) if args.dry_run else wb
    params = NoiseAreaParams(lookback=args.lookback, check_every=args.check_every,
                             disaster_stop_pct=args.disaster_stop_pct, sizing=args.sizing,
                             target_daily_vol=args.target_vol, max_leverage=args.max_leverage)
    execp = ExecutionParams(max_spread_ticks=args.max_spread_ticks, passive_imbalance=args.passive_imbalance)
    cfg = EngineConfig(spec=spec, symbol=args.contract, params=params, execution=execp,
                       max_contracts=args.max_contracts, max_daily_loss_pct=args.max_daily_loss_pct,
                       log_dir=LOG_DIR)
    log = logging.getLogger("futures")
    log.info("STARTUP code=%s mode=%s root=%s contract=%s session=%s-%s params=%s exec=%s max_contracts=%d "
             "env=%s", git_commit(), "DRY-RUN" if args.dry_run else "LIVE", spec.root, symbol,
             spec.session_open, session_close(spec, today), params, execp, args.max_contracts,
             os.environ.get("WEBULL_ENVIRONMENT", "prod"))
    engine = FuturesEngine(broker, cfg)
    last_beat = 0.0
    while True:
        try:
            engine.step()
        except Exception:
            log.exception("step failed; retrying next poll")
        if time.time() - last_beat > 300:
            s = engine.session
            log.info("HEARTBEAT day=%s contract=%s position=%s trade=%s realized=$%.2f done=%s%s",
                     engine.day, engine.symbol, s.position if s else None,
                     bool(engine.trade), engine.realized_today, engine.done_for_day,
                     f" no_trade={engine.no_trade_reason}" if engine.no_trade_reason else "")
            last_beat = time.time()
        now = dt.datetime.now(ET)
        time.sleep(max(1.0, 62 - now.second) if now.second > 3 else 3.0)  # wake ~2-3s after each minute


if __name__ == "__main__":
    main()
