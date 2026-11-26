"""IBS mean-reversion daemon (Alpaca stocks/ETFs, paper by default).

Once per trading day, two minutes before the close (early closes included),
it reads each signal symbol's session so far (IEX 1-minute bars), applies
src/strategy/ibs_reversion.decide(), and trades the vehicle (QQQ -> TQQQ in
3x mode) with marketable orders so fills land at/near the close.

Safety:
  * paper trading unless --live is passed
  * --dry-run logs decisions without sending orders
  * drawdown kill-switch (--halt-dd, default 35%): no new entries once equity
    is that far below its peak; exits keep working. Reset with --reset-peak.
  * single instance (logs/ibs_trader.lock), broker positions are the source of
    truth, state (entry dates, equity peak) lives in logs/ibs_state.json

Usage:
  python run_ibs_trader.py                    # QQQ via TQQQ, 67% gross, paper
  python run_ibs_trader.py --symbols QQQ IWM  # more trades, deeper drawdowns
  python run_ibs_trader.py --vehicle 1x --gross 1.0
  python run_ibs_trader.py --once --dry-run   # evaluate right now and exit
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from src.strategy.ibs_reversion import (  # noqa: E402
    IBSConfig,
    SessionSnapshot,
    decide,
    ibs,
    target_weights,
)

ET = ZoneInfo("America/New_York")
LOG_PATH = ROOT / "logs" / "ibs_trader.log"
STATE_PATH = ROOT / "logs" / "ibs_state.json"
LOCK_PATH = ROOT / "logs" / "ibs_trader.lock"


def log(msg: str):
    line = f"[{dt.datetime.now(ET):%Y-%m-%d %H:%M:%S} ET] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def code_version() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return "unknown"


def acquire_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[!] Another IBS trader is already running (logs/ibs_trader.lock). Exiting.")
        sys.exit(1)
    return fh


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {"entries": {}, "peak_equity": 0.0, "last_run": None}


def save_state(state: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2))


class Broker:
    """Thin wrapper over alpaca-py so the decision logic stays testable."""

    def __init__(self, paper: bool):
        from alpaca.data.historical.stock import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        key, secret = os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
        if not key or not secret:
            raise SystemExit("ALPACA_API_KEY / ALPACA_SECRET_KEY missing in .env")
        self.trading = TradingClient(key, secret, paper=paper)
        self.data = StockHistoricalDataClient(key, secret)

    def clock(self):
        return self.trading.get_clock()

    def equity(self) -> float:
        return float(self.trading.get_account().equity)

    def positions(self) -> Dict[str, float]:
        return {p.symbol: float(p.qty) for p in self.trading.get_all_positions()}

    def snapshot(self, symbol: str, now_et: dt.datetime) -> Optional[SessionSnapshot]:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        start = dt.datetime.combine(now_et.date(), dt.time(9, 30), tzinfo=ET)
        bars = self.data.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame(1, TimeFrameUnit.Minute),
            start=start, end=now_et, feed=DataFeed.IEX)).df
        if bars is None or bars.empty:
            return None
        daily = self.data.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame.Day,
            start=start - dt.timedelta(days=10), end=start, feed=DataFeed.IEX)).df
        prior_high = None
        if daily is not None and not daily.empty:
            # Alpaca stamps today's daily bar at 00:00 ET, so ``end=09:30``
            # still returns it. Keep strictly earlier sessions only.
            idx = daily.index.get_level_values(-1)
            days = idx.tz_convert(ET).date if idx.tz is not None else idx.date
            prior = daily[[d < now_et.date() for d in days]]
            if not prior.empty:
                prior_high = float(prior["high"].iloc[-1])
        return SessionSnapshot(high=float(bars["high"].max()), low=float(bars["low"].min()),
                               close=float(bars["close"].iloc[-1]), prior_high=prior_high)

    def last_price(self, symbol: str) -> float:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestTradeRequest

        t = self.data.get_stock_latest_trade(
            StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX))
        return float(t[symbol].price)

    def market_order(self, symbol: str, qty: int, side: str):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        return self.trading.submit_order(MarketOrderRequest(
            symbol=symbol, qty=qty, side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.DAY))

    def wait_filled(self, order_id, timeout: float = 45.0) -> str:
        deadline = time.time() + timeout
        status = "unknown"
        while time.time() < deadline:
            o = self.trading.get_order_by_id(order_id)
            status = str(o.status).split(".")[-1].lower()
            if status in ("filled", "canceled", "rejected", "expired"):
                return status
            time.sleep(1.0)
        return status


def run_decision(broker, cfg: IBSConfig, state: dict, dry_run: bool, now_et: dt.datetime):
    vehicles = {s: cfg.vehicle_for(s) for s in cfg.symbols}
    positions = broker.positions()
    equity = broker.equity()
    state["peak_equity"] = max(float(state.get("peak_equity") or 0.0), equity)
    dd = equity / state["peak_equity"] - 1.0 if state["peak_equity"] > 0 else 0.0
    halted = cfg.max_drawdown_halt > 0 and dd < -cfg.max_drawdown_halt

    # Broker positions are the source of truth for what we hold.
    holding: Dict[str, int] = {}
    for s, v in vehicles.items():
        if positions.get(v, 0.0) > 0:
            entry = state["entries"].get(s)
            held = 0
            if entry:
                held = max(0, sum(1 for _ in _bdays(dt.date.fromisoformat(entry), now_et.date())))
            holding[s] = held
        else:
            state["entries"].pop(s, None)

    snaps = {}
    for s in cfg.symbols:
        snap = broker.snapshot(s, now_et)
        if snap is not None:
            snaps[s] = snap
            log(f"[{s}] H {snap.high:.2f} L {snap.low:.2f} C {snap.close:.2f} "
                f"prior H {snap.prior_high} IBS {ibs(snap.high, snap.low, snap.close):.3f}"
                f"{' HOLDING ' + vehicles[s] + f' ({holding[s]}d)' if s in holding else ''}")
        else:
            log(f"[{s}] no bars available; holding unchanged")

    dec = decide(snaps, holding, cfg, halted=halted)
    log(f"DECISION exit={dec['exit']} enter={dec['enter']} hold={dec['hold']} "
        f"equity ${equity:,.2f} peak ${state['peak_equity']:,.2f} dd {dd * 100:.1f}%"
        f"{' HALTED (kill-switch)' if halted else ''}")
    if not dec["exit"] and not dec["enter"]:
        return dec

    # 1) exits first, so their cash funds the entries
    for s in dec["exit"]:
        v = vehicles[s]
        qty = int(positions.get(v, 0))
        if qty <= 0:
            continue
        log(f"SELL {qty} {v} (exit {s})" + (" [dry-run]" if dry_run else ""))
        if not dry_run:
            o = broker.market_order(v, qty, "sell")
            log(f"  -> {broker.wait_filled(o.id)}")
        state["entries"].pop(s, None)

    # 2) rebalance every open position to an equal share of gross exposure
    targets = target_weights(dec, cfg)
    if not dry_run:
        equity = broker.equity()
        positions = broker.positions()
    for s, w in targets.items():
        v = vehicles[s]
        price = broker.last_price(v)
        want = int(math.floor(equity * w / price)) if price > 0 else 0
        have = int(positions.get(v, 0))
        delta = want - have
        if s in dec["hold"] and abs(delta) <= max(1, 0.05 * max(have, 1)):
            continue
        if delta == 0:
            continue
        side = "buy" if delta > 0 else "sell"
        log(f"{side.upper()} {abs(delta)} {v} @~${price:.2f} (target {w * 100:.0f}% of "
            f"${equity:,.0f}, {'enter' if s in dec['enter'] else 'rebalance'} {s})"
            + (" [dry-run]" if dry_run else ""))
        if not dry_run:
            o = broker.market_order(v, abs(delta), side)
            log(f"  -> {broker.wait_filled(o.id)}")
        if s in dec["enter"]:
            state["entries"][s] = now_et.date().isoformat()
    return dec


def _bdays(start: dt.date, end: dt.date):
    d = start
    while d < end:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            yield d


def main():
    ap = argparse.ArgumentParser(description="IBS mean-reversion trader")
    ap.add_argument("--symbols", nargs="+", default=["QQQ"])
    ap.add_argument("--vehicle", choices=["1x", "3x"], default="3x")
    ap.add_argument("--gross", type=float, default=0.67, help="fraction of equity deployed (default 0.67)")
    ap.add_argument("--entry-ibs", type=float, default=0.10)
    ap.add_argument("--exit-ibs", type=float, default=0.80)
    ap.add_argument("--minutes-before-close", type=int, default=2)
    ap.add_argument("--halt-dd", type=float, default=0.35, help="kill-switch drawdown (0 = off)")
    ap.add_argument("--reset-peak", action="store_true", help="reset the kill-switch equity peak")
    ap.add_argument("--live", dest="paper", action="store_false", default=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true", help="evaluate now and exit (for testing)")
    args = ap.parse_args()

    lock = acquire_lock()  # noqa: F841 (held for process lifetime)
    cfg = IBSConfig(symbols=args.symbols, entry_ibs=args.entry_ibs, exit_ibs=args.exit_ibs,
                    vehicle=args.vehicle, gross_exposure=args.gross,
                    max_drawdown_halt=args.halt_dd)
    broker = Broker(paper=args.paper)
    state = load_state()
    if args.reset_peak:
        state["peak_equity"] = 0.0
    log(f"STARTUP code={code_version()} mode={'PAPER' if args.paper else 'LIVE'} "
        f"dry_run={args.dry_run} symbols={cfg.symbols} vehicle={cfg.vehicle} "
        f"gross={cfg.gross_exposure} entry<{cfg.entry_ibs} exit>{cfg.exit_ibs} "
        f"halt_dd={cfg.max_drawdown_halt} decide={args.minutes_before_close}m before close")

    if args.once:
        run_decision(broker, cfg, state, args.dry_run, dt.datetime.now(ET))
        save_state(state)
        return

    while True:
        try:
            clock = broker.clock()
            now = dt.datetime.now(ET)
            if clock.is_open:
                close = clock.next_close.astimezone(ET)
                decide_at = close - dt.timedelta(minutes=args.minutes_before_close)
                already = state.get("last_run") == now.date().isoformat()
                if not already and now >= decide_at:
                    run_decision(broker, cfg, state, args.dry_run, now)
                    state["last_run"] = now.date().isoformat()
                    save_state(state)
                    sleep = 300
                elif not already:
                    sleep = max(5, min(300, (decide_at - now).total_seconds() - 1))
                else:
                    sleep = 600
            else:
                nxt = clock.next_open.astimezone(ET)
                sleep = max(60, min(3600, (nxt - now).total_seconds()))
            time.sleep(sleep)
        except KeyboardInterrupt:
            log("Shutdown requested.")
            break
        except Exception as e:  # keep the daemon alive; retry shortly
            log(f"[!] Error: {e!r}; retrying in 30s")
            time.sleep(30)


if __name__ == "__main__":
    main()
