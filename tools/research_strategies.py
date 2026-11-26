"""Fast research backtests of published intraday strategies, priced as options.

Strategies (signals on the underlying, executed with 1DTE ~1.5% ITM options
re-priced by Black-Scholes with spread + fees, same model as replay_backtest):

  noise   Zarattini/Aziz/Barbon 2024 "Beat the Market": noise-area bands from
          the 14-day average |close/open - 1| at each minute-of-day, adjusted
          for the overnight gap; checks only at :00/:30 from 10:00; trailing
          stop = max(upper band, VWAP) (long) / min(lower band, VWAP) (short);
          flat by --flat time.
  orb     Zarattini/Aziz 2023 5-min ORB: direction of the first 5m candle,
          enter at 09:35, stop at the other end of the candle, target N R or
          flat by --flat time.

Usage:
  python tools/research_strategies.py --strategy noise --symbols QQQ SPY
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from option_model import CostModel, choose_contract, daily_iv_table  # noqa: E402
from replay_backtest import load_history  # noqa: E402


def rth_frame(df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex(df.index)
    m = idx.hour * 60 + idx.minute
    out = df[(m >= 570) & (m < 960)].copy()
    out["date"] = pd.DatetimeIndex(out.index).date
    out["mod"] = (pd.DatetimeIndex(out.index).hour * 60 + pd.DatetimeIndex(out.index).minute) - 570
    return out


def price_trade(sym_df_day, entry_ts, exit_ts, entry_px, exit_px, is_long, iv, cost,
                mode="itm", target_delta=None):
    ets = pd.Timestamp(entry_ts) + pd.Timedelta(minutes=1)
    xts = pd.Timestamp(exit_ts) + pd.Timedelta(minutes=1)
    c = choose_contract(entry_px, is_long, iv, mode=mode, target_delta=target_delta, ts=ets)
    m0 = c.mid(entry_px, ets)
    m1 = c.mid(exit_px, xts)
    fill_in = cost.buy_fill(m0)
    fill_out = cost.sell_fill(m1)
    pnl = (fill_out - fill_in) * 100.0 - 2 * cost.fee_per_contract
    return pnl, (m1 - m0) * 100.0, fill_in, abs(c.delta(entry_px, ets))


def noise_strategy(df: pd.DataFrame, iv_tab: dict, cost: CostModel, lookback=14,
                   band_mult=1.0, flat="15:50", first_check="10:00", step=30,
                   use_vwap_stop=True, mode="itm", target_delta=None, max_trades_day=99,
                   direction="both"):
    r = rth_frame(df)
    flat_mod = int(flat[:2]) * 60 + int(flat[3:]) - 570
    first_mod = int(first_check[:2]) * 60 + int(first_check[3:]) - 570
    days = sorted(r["date"].unique())
    opens = r.groupby("date")["open"].first()
    closes = r.groupby("date")["close"].last()
    # move from open at each minute-of-day
    r["move"] = (r["close"] / r["date"].map(opens) - 1.0).abs()
    piv = r.pivot_table(index="date", columns="mod", values="move")
    sigma = piv.rolling(lookback, min_periods=lookback).mean().shift(1)
    trades = []
    for i, d in enumerate(days):
        if i == 0 or d not in sigma.index or sigma.loc[d].isna().all():
            continue
        day = r[r["date"] == d]
        if len(day) < 300:
            continue
        o = float(opens[d])
        pc = float(closes[days[i - 1]])
        sig = sigma.loc[d]
        tp = (day["high"] + day["low"] + day["close"]) / 3.0
        vol = day["volume"].replace(0, 1)
        vwap = (tp * vol).cumsum() / vol.cumsum()
        pos = 0
        entry = None
        n_tr = 0
        iv = iv_tab.get(d, 0.25)
        for ts, row in day.iterrows():
            mod = int(row["mod"])
            s = sig.get(mod, np.nan)
            if not s == s:
                continue
            ub = max(o, pc) * (1 + band_mult * s)
            lb = min(o, pc) * (1 - band_mult * s)
            px = float(row["close"])
            vw = float(vwap.loc[ts])
            # exits (checked every minute on close)
            if pos != 0:
                stop = max(ub, vw) if pos > 0 else min(lb, vw)
                if not use_vwap_stop:
                    stop = ub if pos > 0 else lb
                hit = (px < stop) if pos > 0 else (px > stop)
                if hit or mod >= flat_mod:
                    pnl, fr, fill, dlt = price_trade(day, entry[0], ts, entry[1], px, pos > 0, iv, cost, mode, target_delta)
                    trades.append(dict(date=d, entry_time=entry[0], exit_time=ts, dir="LONG" if pos > 0 else "SHORT",
                                       entry=entry[1], exit=px, pts=(px - entry[1]) * pos, pnl=pnl, frictionless=fr,
                                       reason="EOD" if mod >= flat_mod and not hit else "STOP", delta=dlt, premium=fill))
                    pos = 0
                    if mod >= flat_mod:
                        break
            if mod >= flat_mod:
                break
            if pos == 0 and mod >= first_mod and (mod - first_mod) % step == 0 and n_tr < max_trades_day:
                if px > ub and direction in ("both", "long"):
                    pos, entry, n_tr = 1, (ts, px), n_tr + 1
                elif px < lb and direction in ("both", "short"):
                    pos, entry, n_tr = -1, (ts, px), n_tr + 1
        # (pos closed at flat above)
    return pd.DataFrame(trades)


def orb_strategy(df, iv_tab, cost, target_r=10.0, flat="15:50", mode="itm", target_delta=None,
                 stop_atr_frac=None):
    r = rth_frame(df)
    flat_mod = int(flat[:2]) * 60 + int(flat[3:]) - 570
    trades = []
    for d, day in r.groupby("date"):
        if len(day) < 300:
            continue
        first = day.iloc[:5]
        o, c = float(first["open"].iloc[0]), float(first["close"].iloc[-1])
        hi, lo = float(first["high"].max()), float(first["low"].min())
        if abs(c - o) < 1e-6:
            continue
        pos = 1 if c > o else -1
        entry_ts = first.index[-1]
        entry = c
        stop = lo if pos > 0 else hi
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        tgt = entry + pos * target_r * risk
        iv = iv_tab.get(d, 0.25)
        exit_px, exit_ts, reason = None, None, None
        for ts, row in day.iloc[5:].iterrows():
            mod = int(row["mod"])
            if pos > 0 and row["low"] <= stop:
                exit_px, exit_ts, reason = stop, ts, "STOP"
            elif pos < 0 and row["high"] >= stop:
                exit_px, exit_ts, reason = stop, ts, "STOP"
            elif pos > 0 and row["high"] >= tgt:
                exit_px, exit_ts, reason = tgt, ts, "TARGET"
            elif pos < 0 and row["low"] <= tgt:
                exit_px, exit_ts, reason = tgt, ts, "TARGET"
            elif mod >= flat_mod:
                exit_px, exit_ts, reason = float(row["close"]), ts, "EOD"
            if exit_px is not None:
                break
        if exit_px is None:
            continue
        pnl, fr, fill, dlt = price_trade(day, entry_ts, exit_ts, entry, exit_px, pos > 0, iv, cost, mode, target_delta)
        trades.append(dict(date=d, entry_time=entry_ts, exit_time=exit_ts, dir="LONG" if pos > 0 else "SHORT",
                           entry=entry, exit=exit_px, pts=(exit_px - entry) * pos, pnl=pnl, frictionless=fr,
                           reason=reason, delta=dlt, premium=fill, risk=risk))
    return pd.DataFrame(trades)


def stats(t: pd.DataFrame, label: str) -> dict:
    if t.empty:
        return {"label": label, "trades": 0}
    daily = t.groupby("date").pnl.sum()
    eq = t.pnl.cumsum()
    gl = -t.pnl[t.pnl <= 0].sum()
    return dict(label=label, trades=len(t), win=round((t.pnl > 0).mean() * 100, 1),
                net=round(t.pnl.sum(), 0), exp=round(t.pnl.mean(), 1),
                pf=round(t.pnl[t.pnl > 0].sum() / gl, 2) if gl > 0 else None,
                avg_win=round(t.pnl[t.pnl > 0].mean(), 1), avg_loss=round(t.pnl[t.pnl <= 0].mean(), 1),
                maxdd=round((eq - eq.cummax()).min(), 0),
                sharpe=round(daily.mean() / daily.std() * math.sqrt(252), 2) if daily.std() > 0 else None,
                frictionless=round(t.frictionless.sum(), 0), pts=round(t.pts.sum(), 2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default="noise", choices=["noise", "orb"])
    ap.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    ap.add_argument("--split", default="2026-06-01", help="in-sample before, out-of-sample on/after")
    ap.add_argument("--start", default="2025-11-01")
    ap.add_argument("--data-dir", default="data/history")
    ap.add_argument("--param", nargs="*", default=[])
    args = ap.parse_args()
    params = {}
    for p in args.param:
        k, v = p.split("=", 1)
        try:
            v = float(v) if "." in v else int(v)
        except ValueError:
            v = {"true": True, "false": False}.get(v.lower(), v)
        params[k] = v
    cost = CostModel()
    split = dt.date.fromisoformat(args.split)
    start = dt.date.fromisoformat(args.start)
    allt = []
    for s in args.symbols:
        df = load_history(s, args.data_dir)
        iv = daily_iv_table(df)
        fn = noise_strategy if args.strategy == "noise" else orb_strategy
        t = fn(df, iv, cost, **params)
        if not t.empty:
            t["symbol"] = s
            t = t[t.date >= start]
            allt.append(t)
    t = pd.concat(allt) if allt else pd.DataFrame()
    out = [stats(t, "ALL")]
    if not t.empty:
        out.append(stats(t[t.date < split], "IN"))
        out.append(stats(t[t.date >= split], "OUT"))
        for s in args.symbols:
            out.append(stats(t[t.symbol == s], s))
        for dname in ("LONG", "SHORT"):
            out.append(stats(t[t.dir == dname], dname))
    for o in out:
        print(json.dumps(o))
    if not t.empty:
        p = ROOT / "reports" / "replay" / f"research_{args.strategy}.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        t.to_csv(p, index=False)


if __name__ == "__main__":
    main()
