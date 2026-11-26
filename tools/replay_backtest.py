"""Replay historical 1-minute bars through the *live* LiveTradingEngine.

This is the honest backtest: it runs the exact code the daemon runs (dry-run,
no broker), interleaves all symbols minute by minute so the global discipline
rules (1 position, 2 trades/day, loss lockout) behave as in production, and
re-prices every fill with a Black-Scholes model plus spread and fees
(``tools/option_model.py``) instead of the engine's frictionless
``delta x points`` estimate.

Usage:
    python tools/replay_backtest.py --symbols QQQ SPY --start 2025-12-01 --end 2026-11-25
    python tools/replay_backtest.py --preset live      # current live launcher config
    python tools/replay_backtest.py --set strategy=orb  # any engine kwarg override

Outputs a summary to stdout and trades to reports/replay/<name>_trades.csv.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import math
import os
import re
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from option_model import CostModel, choose_contract, daily_iv_table  # noqa: E402

# Engine kwargs used by run_live_trader.py today (its CLI defaults).
LIVE_PRESET: Dict[str, Any] = dict(
    contract_mode="itm",
    risk_budget=200.0,
    max_contracts=3,
    entry_start_time=dt.time(9, 45),
    min_t1_r=1.5,
    t1_trim_fraction=1.0 / 3.0,
    t2_min_r=2.0,
    t2_max_r=3.0,
    require_rejection_candle=True,
    min_relative_volume=1.0,
    max_entry_distance_atr=0.5,
    max_gap_pct=0.03,
    require_index_trend=True,
    enable_near_retest=True,
    near_retest_trigger_atr=1.5,
    enable_continuation=True,
    max_continuation_entry_atr=1.0,
    continuation_stop_atr=1.0,
    enable_t2_trail=True,
    t2_trail_atr=0.5,
    t2_trail_momentum_atr=0.0,
)

LOG_BUCKETS = [
    ("ARMED", r"\bARMED (LONG|SHORT)"),
    ("CONTINUATION", r"CONTINUATION (LONG|SHORT)"),
    ("CONF_SKIP_RELVOL", r"CONFIRMATION SKIPPED: relative volume"),
    ("SKIP_TREND", r"skipped: QQQ/SPY trend|SKIPPED: QQQ/SPY trend|ENTRY SKIPPED: QQQ/SPY"),
    ("EXPIRED_EXTENSION", r"Setup expired: price extended"),
    ("EXPIRED_TIME", r"Setup expired after"),
    ("EXPIRED_WINDOW", r"Setup expired at 11:00"),
    ("RETEST_FAILED", r"RETEST FAILED"),
    ("WEAK_RETEST", r"WEAK RETEST"),
    ("WAIT_ROOM", r"WAITING for room"),
    ("SKIP_T1_R", r"ENTRY SKIPPED: T1"),
    ("SKIP_CHASE", r"no chasing"),
    ("NO_SIZE", r"NO SIZE"),
    ("GATE", r"GATE:"),
]


def load_history(symbol: str, data_dir: str) -> pd.DataFrame:
    path = Path(data_dir) / f"{symbol}_1m.csv"
    df = pd.read_csv(path, index_col=0, parse_dates=True)
    df.index = pd.DatetimeIndex(df.index)
    if df.index.tz is not None:
        df.index = df.index.tz_convert("America/New_York").tz_localize(None)
    return df.sort_index()


def _session_dates(df: pd.DataFrame) -> List[dt.date]:
    idx = pd.DatetimeIndex(df.index)
    mins = idx.hour * 60 + idx.minute
    rth = idx[(mins >= 570) & (mins < 960)]
    return sorted(set(rth.date))


def run_chunk(job: Dict[str, Any]) -> Dict[str, Any]:
    """Replay one contiguous block of sessions (runs in a worker process)."""
    os.chdir(ROOT)
    import src.execution.live_engine as live_engine_mod
    from src.execution.live_engine import LiveTradingEngine
    from src.execution.trade_logger import TradeLogger

    # UPPER_CASE overrides patch module constants (e.g. MAX_EXTENSION_ATR=2.0).
    for name, value in job["engine_kwargs"].items():
        if name.isupper():
            setattr(live_engine_mod, name, value)

    symbols: List[str] = job["symbols"]
    days: List[dt.date] = job["days"]
    warm_days: List[dt.date] = job["warm_days"]
    kwargs: Dict[str, Any] = {k: v for k, v in job["engine_kwargs"].items() if not k.isupper()}
    cost = CostModel(**job.get("cost", {}))
    contract_mode = kwargs.get("contract_mode", "itm")
    target_delta = job.get("target_delta")

    data = {s: load_history(s, job["data_dir"]) for s in symbols}
    iv_tables = {s: daily_iv_table(data[s]) for s in symbols}
    prior_close: Dict[str, Dict[dt.date, float]] = {}
    for s in symbols:
        idx = pd.DatetimeIndex(data[s].index)
        mins = idx.hour * 60 + idx.minute
        rth = data[s][(mins >= 570) & (mins < 960)]
        closes = rth["close"].groupby(pd.DatetimeIndex(rth.index).date).last()
        prior_close[s] = closes.shift(1).to_dict()

    counters: collections.Counter = collections.Counter()
    compiled = [(k, re.compile(p)) for k, p in LOG_BUCKETS]

    def log(msg: str):
        for key, rx in compiled:
            if rx.search(msg):
                counters[key] += 1
                break

    trades: List[Dict[str, Any]] = []
    open_trade: Dict[str, Any] = {}

    class ReplayEngine(LiveTradingEngine):
        def bootstrap_premarket(self, symbol, stock_client=None, session_date=None):
            asset = self.assets.get(symbol)
            if asset is not None and session_date is not None:
                pc = prior_close[symbol].get(session_date)
                if pc and pc == pc:
                    asset.prior_close = float(pc)
            self.premarket_bootstrapped[symbol] = session_date

        def _execute_entry(self, asset, fill_price, level, bar_time, atr=0.0,
                           retest_bar=None, continuation=False, **kw):
            ok = super()._execute_entry(asset, fill_price, level, bar_time, atr=atr,
                                        retest_bar=retest_bar, continuation=continuation, **kw)
            if ok:
                ts = pd.Timestamp(bar_time) + pd.Timedelta(minutes=1)  # fill at bar close
                is_call = asset.contract_type == "CALL"
                iv = iv_tables[asset.symbol].get(ts.date(), 0.25)
                c = choose_contract(fill_price, is_call, iv, mode=contract_mode,
                                    target_delta=target_delta, ts=ts)
                mid = c.mid(fill_price, ts)
                open_trade[asset.symbol] = dict(
                    symbol=asset.symbol,
                    date=ts.date().isoformat(),
                    entry_time=str(ts),
                    direction=asset.direction.value,
                    setup=getattr(asset, "entry_setup_label", None)
                    or (asset.setup_type.value if asset.setup_type else ""),
                    source=asset.retest_level_source,
                    entry_under=float(fill_price),
                    level=float(level),
                    stop=float(asset.initial_stop_price),
                    hard_stop=float(asset.hard_stop_price),
                    risk_pts=float(asset.initial_risk_points),
                    t1=float(asset.target_hod_lod),
                    t2=float(asset.target_t2),
                    atr=float(atr),
                    qty=int(asset.contracts_initial),
                    strike=c.strike,
                    iv=iv,
                    entry_mid=mid,
                    entry_fill=cost.buy_fill(mid),
                    entry_delta=c.delta(fill_price, ts),
                    contract=c,
                    legs=[],
                )
            return ok

        def _trim_t1(self, asset, bar_time, trigger_price):
            before = asset.contracts_open
            super()._trim_t1(asset, bar_time, trigger_price)
            trimmed = before - asset.contracts_open
            t = open_trade.get(asset.symbol)
            if t is not None and trimmed > 0:
                ts = pd.Timestamp(bar_time) + pd.Timedelta(minutes=1)
                t["legs"].append(("T1_TRIM", str(ts), float(trigger_price), trimmed))

        def _exit_trade(self, asset, exit_price, reason, bar_time=None):
            qty = asset.contracts_open
            t = open_trade.get(asset.symbol)
            ok = super()._exit_trade(asset, exit_price, reason, bar_time=bar_time)
            if ok and t is not None:
                ts = pd.Timestamp(bar_time) + pd.Timedelta(minutes=1)
                t["legs"].append((reason, str(ts), float(exit_price), qty))
                t["exit_reason"] = reason
                t["exit_time"] = str(ts)
                t["mfe_pts"] = None
                trades.append(finalize(t))
                open_trade.pop(asset.symbol, None)
            return ok

    def finalize(t: Dict[str, Any]) -> Dict[str, Any]:
        c = t.pop("contract")
        is_long = t["direction"] == "LONG"
        pnl = 0.0
        pts_weighted = 0.0
        frictionless = 0.0
        for reason, ts_s, px, q in t["legs"]:
            ts = pd.Timestamp(ts_s)
            mid = c.mid(px, ts)
            pnl += (cost.sell_fill(mid) - t["entry_fill"]) * 100.0 * q
            pnl -= 2 * cost.fee_per_contract * q
            frictionless += (mid - t["entry_mid"]) * 100.0 * q
            pts = (px - t["entry_under"]) if is_long else (t["entry_under"] - px)
            pts_weighted += pts * q
        qty = max(1, t["qty"])
        t["avg_pts"] = pts_weighted / qty
        t["r_mult"] = t["avg_pts"] / t["risk_pts"] if t["risk_pts"] > 0 else 0.0
        t["pnl"] = round(pnl, 2)
        t["pnl_frictionless_option"] = round(frictionless, 2)
        t["pnl_delta_only"] = round(t["avg_pts"] * qty * 100.0 * abs(t["entry_delta"]), 2)
        t["cost_drag"] = round(frictionless - pnl, 2)
        t["legs"] = json.dumps(t["legs"])
        return t

    tmpdir = tempfile.mkdtemp(prefix="replay_")
    engine = ReplayEngine(symbols=symbols, dry_run=True, log_callback=log, **kwargs)
    engine.trade_logger = TradeLogger(log_dir=tmpdir)

    all_days = list(warm_days) + list(days)
    day_set = set(days)
    for d in all_days:
        frames = []
        for s in symbols:
            df = data[s]
            day_df = df.loc[str(d)]
            if day_df.empty:
                continue
            day_df = day_df.assign(sym=s)
            frames.append(day_df)
        if not frames:
            continue
        merged = pd.concat(frames).sort_index(kind="stable")
        warm = d not in day_set
        for ts, row in zip(merged.index, merged.itertuples(index=False)):
            bar = {"timestamp": ts, "open": row.open, "high": row.high,
                   "low": row.low, "close": row.close, "volume": row.volume}
            engine.on_new_bar(row.sym, bar, warmup=warm)
    # Anything still open at the end is ignored (flatten happens at 15:30).
    return {"trades": trades, "counters": dict(counters)}


def summarize(trades: pd.DataFrame, n_days: int, label: str) -> Dict[str, Any]:
    if trades.empty:
        return {"label": label, "trades": 0, "days": n_days}
    wins = trades[trades.pnl > 0]
    losses = trades[trades.pnl <= 0]
    gross_win = wins.pnl.sum()
    gross_loss = -losses.pnl.sum()
    eq = trades.pnl.cumsum()
    dd = (eq - eq.cummax()).min()
    daily = trades.groupby("date").pnl.sum()
    sharpe = (daily.mean() / daily.std() * math.sqrt(252)) if len(daily) > 2 and daily.std() > 0 else 0.0
    return {
        "label": label,
        "days": n_days,
        "trades": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1),
        "net_pnl": round(trades.pnl.sum(), 2),
        "avg_win": round(wins.pnl.mean(), 2) if len(wins) else 0.0,
        "avg_loss": round(losses.pnl.mean(), 2) if len(losses) else 0.0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else float("inf"),
        "expectancy": round(trades.pnl.mean(), 2),
        "avg_R": round(trades.r_mult.mean(), 3),
        "max_dd": round(dd, 2),
        "sharpe_daily": round(sharpe, 2),
        "cost_drag_total": round(trades.cost_drag.sum(), 2),
        "pnl_delta_only": round(trades.pnl_delta_only.sum(), 2),
    }


def parse_override(s: str):
    k, v = s.split("=", 1)
    if v.lower() in ("true", "false"):
        return k, v.lower() == "true"
    if re.fullmatch(r"\d{1,2}:\d{2}", v):
        h, m = v.split(":")
        return k, dt.time(int(h), int(m))
    try:
        return k, int(v)
    except ValueError:
        pass
    try:
        return k, float(v)
    except ValueError:
        return k, v


def run(symbols, start, end, data_dir, engine_kwargs, cost=None, workers=None,
        chunk_days=21, target_delta=None, label="run"):
    data0 = load_history(symbols[0], data_dir)
    all_dates = _session_dates(data0)
    days = [d for d in all_dates if start <= d <= end]
    jobs = []
    for i in range(0, len(days), chunk_days):
        block = days[i:i + chunk_days]
        first_idx = all_dates.index(block[0])
        warm = all_dates[max(0, first_idx - 2):first_idx]
        jobs.append(dict(symbols=symbols, days=block, warm_days=warm,
                         engine_kwargs=engine_kwargs, data_dir=data_dir,
                         cost=cost or {}, target_delta=target_delta))
    results = []
    with ProcessPoolExecutor(max_workers=workers or min(len(jobs), os.cpu_count() or 4)) as ex:
        for r in ex.map(run_chunk, jobs):
            results.append(r)
    trades = pd.DataFrame([t for r in results for t in r["trades"]])
    counters = collections.Counter()
    for r in results:
        counters.update(r["counters"])
    if not trades.empty:
        trades = trades.sort_values("entry_time").reset_index(drop=True)
    return trades, dict(counters), len(days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    ap.add_argument("--start", default="2025-12-01")
    ap.add_argument("--end", default="2026-11-25")
    ap.add_argument("--data-dir", default="data/history")
    ap.add_argument("--preset", default="live", choices=["live", "engine_default"])
    ap.add_argument("--set", nargs="*", default=[], help="engine kwarg overrides k=v")
    ap.add_argument("--target-delta", type=float, default=None)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--name", default=None)
    args = ap.parse_args()

    kwargs = dict(LIVE_PRESET) if args.preset == "live" else {}
    for s in args.set:
        k, v = parse_override(s)
        kwargs[k] = v
    start = dt.date.fromisoformat(args.start)
    end = dt.date.fromisoformat(args.end)
    name = args.name or f"{args.preset}_{'-'.join(args.symbols)}"
    trades, counters, n_days = run(args.symbols, start, end, args.data_dir, kwargs,
                                   workers=args.workers, target_delta=args.target_delta,
                                   label=name)
    out = ROOT / "reports" / "replay"
    out.mkdir(parents=True, exist_ok=True)
    if not trades.empty:
        trades.to_csv(out / f"{name}_trades.csv", index=False)
    summ = summarize(trades, n_days, name)
    print(json.dumps(summ, indent=2))
    print("funnel:", json.dumps(counters, indent=2))
    if not trades.empty:
        print(trades.groupby("exit_reason").agg(n=("pnl", "size"), pnl=("pnl", "sum"),
                                                avgR=("r_mult", "mean")).round(2))
        print(trades.groupby("symbol").agg(n=("pnl", "size"), pnl=("pnl", "sum"),
                                           avgR=("r_mult", "mean")).round(2))


if __name__ == "__main__":
    main()
