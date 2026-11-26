"""Backtest the IBS reversion strategy with the *live* decision code.

Signals come from src/strategy/ibs_reversion.decide() fed with a 1-minute
snapshot of each session up to ``--decision`` (default 15:58 ET): the bot
cannot see the final bar. Orders fill at the official close of the traded
vehicle (QQQ/IWM or TQQQ/TNA daily bars), costs per side in bps.

Rebalancing mirrors the live trader: weights only change on days when a
position is entered or exited; then every open position is reset to an equal
share of gross exposure. Between those days positions drift with returns.

Usage:
  python tools/backtest_ibs.py --symbols QQQ IWM --vehicle 3x
  python tools/backtest_ibs.py --symbols QQQ --vehicle 1x --start 2020-01-01
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.strategy.ibs_reversion import IBSConfig, SessionSnapshot, decide, target_weights  # noqa: E402


def session_snapshots(sym: str, cut: dt.time, data_dir: Path) -> pd.DataFrame:
    df = pd.read_csv(data_dir / f"{sym}_1m.csv", index_col=0, parse_dates=True)
    idx = pd.DatetimeIndex(df.index)
    mins = idx.hour * 60 + idx.minute
    rth = df[(mins >= 570) & (mins < 960)]
    ridx = pd.DatetimeIndex(rth.index)
    day = ridx.normalize()
    full = rth.groupby(day).agg(high=("high", "max"), low=("low", "min"), close=("close", "last"))
    rmins = ridx.hour * 60 + ridx.minute
    cut_m = cut.hour * 60 + cut.minute
    part = rth[rmins < cut_m]
    pday = pd.DatetimeIndex(part.index).normalize()
    snap = part.groupby(pday).agg(high=("high", "max"), low=("low", "min"), close=("close", "last"))
    snap["prior_high"] = full["high"].shift(1).reindex(snap.index)
    return snap


def load_daily(sym: str) -> pd.DataFrame:
    df = pd.read_csv(ROOT / "data" / "daily" / f"{sym}_1d.csv", index_col=0, parse_dates=True)
    df.index = pd.DatetimeIndex(df.index).normalize()
    return df[~df.index.duplicated(keep="last")]


def run(cfg: IBSConfig, start: str, end: str, data_dir: Path, cost_bps: float):
    snaps = {s: session_snapshots(s, cfg.decision_time, data_dir) for s in cfg.symbols}
    veh = {s: cfg.vehicle_for(s) for s in cfg.symbols}
    px = {s: load_daily(veh[s])["close"] for s in cfg.symbols}
    days = sorted(set.intersection(*[set(v.index) for v in snaps.values()]))
    days = [d for d in days if pd.Timestamp(start) <= d <= pd.Timestamp(end)]

    equity, peak = 1.0, 1.0
    weights = {}             # signal symbol -> fraction of equity (drifting)
    holding = {}             # signal symbol -> days held
    entry_px = {}
    curve, trades = [], []
    prev_day = None
    for d in days:
        # 1) mark-to-market from the previous close to today's close
        if prev_day is not None and weights:
            pnl = 0.0
            for s, w in list(weights.items()):
                p0, p1 = px[s].get(prev_day), px[s].get(d)
                if p0 and p1:
                    r = p1 / p0 - 1.0
                    pnl += w * r
                    weights[s] = w * (1 + r)
            equity *= 1.0 + pnl
            tot = 1.0 + pnl
            weights = {s: w / tot for s, w in weights.items()}
            for s in holding:
                holding[s] += 1
        peak = max(peak, equity)
        halted = cfg.max_drawdown_halt > 0 and equity / peak - 1.0 < -cfg.max_drawdown_halt
        # 2) decision with the pre-close snapshot
        today = {}
        for s in cfg.symbols:
            if d in snaps[s].index:
                row = snaps[s].loc[d]
                ph = row["prior_high"]
                today[s] = SessionSnapshot(float(row["high"]), float(row["low"]),
                                           float(row["close"]), None if ph != ph else float(ph))
        dec = decide(today, holding, cfg, halted=halted)
        if dec["exit"] or dec["enter"]:
            new_w = target_weights(dec, cfg)
            turnover = sum(abs(new_w.get(s, 0.0) - weights.get(s, 0.0))
                           for s in set(new_w) | set(weights))
            equity *= 1.0 - turnover * cost_bps / 1e4
            for s in dec["exit"]:
                p = px[s].get(d)
                if p and s in entry_px:
                    trades.append(dict(symbol=s, vehicle=veh[s], entry=entry_px[s][0],
                                       exit=d.date().isoformat(), days=holding[s],
                                       ret_pct=round((p / entry_px[s][1] - 1) * 100, 3)))
                holding.pop(s, None)
                entry_px.pop(s, None)
            for s in dec["enter"]:
                holding[s] = 0
                entry_px[s] = (d.date().isoformat(), px[s].get(d))
            weights = new_w
        curve.append((d, equity))
        prev_day = d
    eq = pd.Series(dict(curve))
    return eq, pd.DataFrame(trades)


def stats(eq: pd.Series, trades: pd.DataFrame, start=None, end=None) -> dict:
    e = eq
    if start:
        e = e[e.index >= pd.Timestamp(start)]
    if end:
        e = e[e.index < pd.Timestamp(end)]
    if len(e) < 30:
        return {}
    r = e.pct_change().dropna()
    yrs = len(r) / 252
    cagr = (e.iloc[-1] / e.iloc[0]) ** (1 / yrs) - 1
    dd = (e / e.cummax() - 1).min()
    t = trades
    if not t.empty:
        t = t[(pd.to_datetime(t.exit) >= e.index[0]) & (pd.to_datetime(t.exit) <= e.index[-1])]
    yearly = e.resample("YE").last().pct_change()
    yearly.iloc[0] = e.resample("YE").last().iloc[0] / e.iloc[0] - 1
    return dict(
        cagr_pct=round(cagr * 100, 1),
        sharpe=round(r.mean() / r.std() * math.sqrt(252), 2) if r.std() > 0 else 0.0,
        max_dd_pct=round(dd * 100, 1),
        trades=int(len(t)),
        trades_per_year=round(len(t) / yrs, 1),
        win_rate_pct=round(float((t.ret_pct > 0).mean()) * 100, 1) if len(t) else None,
        avg_trade_pct=round(float(t.ret_pct.mean()), 2) if len(t) else None,
        worst_trade_pct=round(float(t.ret_pct.min()), 2) if len(t) else None,
        avg_days=round(float(t.days.mean()), 1) if len(t) else None,
        by_year={str(k.year): round(v * 100, 1) for k, v in yearly.items()},
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["QQQ", "IWM"])
    ap.add_argument("--vehicle", choices=["1x", "3x"], default="3x")
    ap.add_argument("--entry-ibs", type=float, default=0.10)
    ap.add_argument("--exit-ibs", type=float, default=0.80)
    ap.add_argument("--gross", type=float, default=1.0)
    ap.add_argument("--decision", default="15:58")
    ap.add_argument("--cost-bps", type=float, default=None)
    ap.add_argument("--start", default="2020-02-01")
    ap.add_argument("--end", default="2026-11-25")
    ap.add_argument("--data-dir", default="data/history_long")
    ap.add_argument("--halt-dd", type=float, default=0.0,
                    help="kill-switch: no new entries below this drawdown from peak (0 = off)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    h, m = map(int, args.decision.split(":"))
    cfg = IBSConfig(symbols=args.symbols, entry_ibs=args.entry_ibs, exit_ibs=args.exit_ibs,
                    vehicle=args.vehicle, gross_exposure=args.gross, decision_time=dt.time(h, m),
                    max_drawdown_halt=args.halt_dd)
    cost = args.cost_bps if args.cost_bps is not None else (5.0 if args.vehicle == "3x" else 3.0)
    eq, trades = run(cfg, args.start, args.end, ROOT / args.data_dir, cost)
    out = {"config": f"{'+'.join(args.symbols)} {args.vehicle} entry<{args.entry_ibs} "
                     f"exit>{args.exit_ibs} gross {args.gross} decide {args.decision} cost {cost}bps",
           "all": stats(eq, trades), "2020-2022": stats(eq, trades, end="2023-01-01"),
           "2023-2026": stats(eq, trades, start="2023-01-01")}
    print(json.dumps(out, indent=1 if not args.json else None))
    rep = ROOT / "reports" / "ibs"
    rep.mkdir(parents=True, exist_ok=True)
    tag = f"{'-'.join(args.symbols)}_{args.vehicle}"
    eq.to_csv(rep / f"equity_{tag}.csv", header=["equity"])
    trades.to_csv(rep / f"trades_{tag}.csv", index=False)


if __name__ == "__main__":
    main()
