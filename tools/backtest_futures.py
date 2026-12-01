"""Backtest the live noise-area strategy code on 1-minute bars.

Default data is the free MNQ proxy: QQQ 1m RTH bars (data/history_long/QQQ_1m.csv,
2020-2026) scaled by ``--scale`` (NQ/QQQ ~ 41) into MNQ index points. Any CSV
with timestamp,open,high,low,close,volume (ET, bar start) works, e.g. real MNQ
bars, with ``--scale 1``.

Costs per contract per side: ``--slip-ticks`` ticks + ``--fee`` USD.
Sizing: the same ``size_contracts`` the live bot uses, on running equity.

    python tools/backtest_futures.py
    python tools/backtest_futures.py --start 2023-01-01 --slip-ticks 2
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.futures.instruments import SPECS, session_close  # noqa: E402
from src.futures.noise_area import (Bar, NoiseAreaParams, NoiseAreaSession, build_context,  # noqa: E402
                                    size_contracts, split_sessions)


def load_bars(path: Path, scale: float) -> list[Bar]:
    df = pd.read_csv(path, parse_dates=["timestamp"])
    return [Bar(ts.to_pydatetime(), o * scale, h * scale, l * scale, c * scale, v)
            for ts, o, h, l, c, v in zip(df["timestamp"], df["open"], df["high"], df["low"],
                                         df["close"], df["volume"])]


def run(bars: list[Bar], root: str, params: NoiseAreaParams, equity0: float, max_contracts: int,
        slip_ticks: float, fee: float, start: str | None = None, end: str | None = None) -> pd.DataFrame:
    spec = SPECS[root]
    sessions = split_sessions(bars, spec.session_open, lambda d: session_close(spec, d))
    days = sorted(sessions)
    equity, trades, traded_days = equity0, [], []
    for i, day in enumerate(days):
        if (start and str(day) < start) or (end and str(day) > end):
            continue
        traded_days.append(day)
        ctx = build_context([sessions[d] for d in days[max(0, i - 40):i]], spec.session_open, params)
        if ctx is None:
            continue
        s = NoiseAreaSession(ctx, params, spec.session_open, session_close(spec, day))
        open_t = None
        for bar in sessions[day]:
            for sig in s.on_bar(bar):
                if sig.action == "ENTER":
                    qty = size_contracts(equity, sig.price, spec.point_value, ctx.daily_vol, params, max_contracts)
                    if qty <= 0:
                        s.mark_flat()
                        continue
                    px = sig.price + sig.side * slip_ticks * spec.tick_size
                    s.mark_entered(sig.side, sig.price)  # stop anchored like live (fill ~ signal)
                    open_t = dict(day=day, side=sig.side, qty=qty, entry=px, entry_time=bar.start,
                                  equity_before=equity)
                elif open_t:
                    px = sig.price - open_t["side"] * slip_ticks * spec.tick_size
                    gross = (px - open_t["entry"]) * open_t["side"] * open_t["qty"] * spec.point_value
                    net = gross - 2 * fee * open_t["qty"]
                    equity += net
                    trades.append({**open_t, "exit": px, "exit_time": bar.start, "reason": sig.reason,
                                   "pnl": net, "equity": equity})
                    open_t = None
    t = pd.DataFrame(trades)
    t.attrs["days"] = traded_days
    return t


def report(t: pd.DataFrame, equity0: float) -> None:
    if t.empty:
        print("no trades")
        return
    days = t.attrs.get("days") or sorted(set(t["day"]))
    daily = t.groupby("day")["pnl"].sum().reindex(days, fill_value=0.0)
    eq = equity0 + daily.cumsum()
    dd = (eq - eq.cummax()).min()
    sharpe = daily.mean() / daily.std() * math.sqrt(252) if daily.std() > 0 else float("nan")
    print(f"sessions {len(days)}  trades {len(t)}  days with a trade {(daily != 0).sum()}  "
          f"win rate {(t['pnl'] > 0).mean():.1%}  avg ${t['pnl'].mean():.2f}  net ${t['pnl'].sum():,.0f}  "
          f"max DD ${dd:,.0f}  Sharpe {sharpe:.2f}  avg qty {t['qty'].mean():.2f}")
    print("exit reasons:", t["reason"].value_counts().to_dict())
    t = t.assign(year=pd.to_datetime(t["day"]).dt.year)
    print(t.groupby("year").agg(trades=("pnl", "size"), win=("pnl", lambda x: (x > 0).mean()),
                                net=("pnl", "sum")).round(2).to_string())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default=str(ROOT / "data/history_long/QQQ_1m.csv"))
    ap.add_argument("--scale", type=float, default=41.0)
    ap.add_argument("--root", default="MNQ")
    ap.add_argument("--equity", type=float, default=50_000.0)
    ap.add_argument("--max-contracts", type=int, default=1)
    ap.add_argument("--slip-ticks", type=float, default=1.0)
    ap.add_argument("--fee", type=float, default=0.62, help="USD per contract per side")
    ap.add_argument("--lookback", type=int, default=14)
    ap.add_argument("--check-every", type=int, default=30)
    ap.add_argument("--disaster-stop-pct", type=float, default=0.015)
    ap.add_argument("--sizing", default="fixed", choices=["fixed", "voltarget"])
    ap.add_argument("--target-vol", type=float, default=0.02)
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--out", help="write trades CSV here")
    a = ap.parse_args()
    params = NoiseAreaParams(lookback=a.lookback, check_every=a.check_every,
                             disaster_stop_pct=a.disaster_stop_pct, sizing=a.sizing,
                             target_daily_vol=a.target_vol)
    t = run(load_bars(Path(a.csv), a.scale), a.root, params, a.equity, a.max_contracts,
            a.slip_ticks, a.fee, a.start, a.end)
    report(t, a.equity)
    if a.out and not t.empty:
        t.to_csv(a.out, index=False)


if __name__ == "__main__":
    main()
