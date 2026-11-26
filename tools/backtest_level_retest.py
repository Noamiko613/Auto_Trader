"""VWAP / premarket-level retest scalper with tight stops, priced as options.

The user's idea: wait for price to trend away from a key level (VWAP or the
premarket high/low), buy the first wick-retest that is rejected (closes back on
the trend side), keep a tight stop just beyond the retest, take profit at a
fixed R multiple (optional breakeven), flat by 15:50.

Signals use completed 1-minute bars only (entry at the retest bar's close).
The level the bar retests is the VWAP of the *previous* bar (no look-ahead).
Stops/targets are touch-based; if a bar touches both, the stop is assumed
first. Stop fills pay ``--stop-slip`` extra underlying points. Every trade is
re-priced as the live executor's option (next-day expiry, 1.5% ITM) with the
same spread/fee model as tools/replay_backtest.py.

  python tools/backtest_level_retest.py                  # parameter sweep
  python tools/backtest_level_retest.py --one level=vwap stop_buf=0.25 target_r=2
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from option_model import CostModel, choose_contract, daily_iv_table  # noqa: E402

DEFAULT = dict(
    level="vwap",        # vwap | pm | both
    k5=3,                # last k completed 5m closes on the trend side of the level
    ext_atr=1.0,         # price must have moved >= ext_atr x ATR away since last touch
    tol_atr=0.10,        # retest = low within tol_atr x ATR of the level ...
    pen_atr=0.30,        # ... and no deeper than pen_atr x ATR through it
    rejection=True,      # retest bar must close in trend direction (c > o for longs)
    ema_filter=True,     # 5m EMA9 vs EMA21 must agree with the direction
    stop_buf=0.25,       # stop = beyond retest wick/level by stop_buf x ATR
    max_risk_atr=1.5,    # skip if the stop is farther than this
    target_r=2.0,        # take profit at target_r x risk (0 = hold to flat)
    be_r=0.0,            # move stop to entry after +be_r R (0 = off)
    start="09:45", last_entry="15:00", flat="15:50",
    max_trades=2, stop_after_loss=True,
    stop_slip=0.02,
)

_DAYS: dict = {}


def _mod(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:]) - 570


def prepare(symbol: str, data_dir: str):
    df = pd.read_csv(ROOT / data_dir / f"{symbol}_1m.csv", index_col=0, parse_dates=True).sort_index()
    iv_tab = daily_iv_table(df)
    idx = pd.DatetimeIndex(df.index)
    mins = idx.hour * 60 + idx.minute
    df["date"] = idx.date
    df["m"] = mins - 570
    pm = df[(mins >= 240) & (mins < 570)].groupby("date").agg(pmh=("high", "max"), pml=("low", "min"))
    rth = df[(mins >= 570) & (mins < 960)]
    # 5m bars over RTH for ATR / EMAs (ATR carries across days)
    r5 = rth.copy()
    r5["b5"] = r5["m"] // 5
    g = r5.groupby(["date", "b5"])
    b5 = g.agg(o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"))
    pc = b5["c"].shift(1)
    tr = np.maximum(b5["h"] - b5["l"], np.maximum((b5["h"] - pc).abs(), (b5["l"] - pc).abs()))
    b5["atr"] = tr.rolling(14, min_periods=5).mean()
    b5["ema9"] = b5["c"].ewm(span=9, adjust=False).mean()
    b5["ema21"] = b5["c"].ewm(span=21, adjust=False).mean()
    days = []
    prev_atr = np.nan
    for d, day in rth.groupby("date"):
        if len(day) < 380:
            continue
        o, h, l, c, v = (day[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume"))
        m = day["m"].to_numpy(int)
        tp = (h + l + c) / 3.0
        vv = np.where(v > 0, v, 1.0)
        vwap = np.cumsum(tp * vv) / np.cumsum(vv)
        bd = b5.loc[d]
        n = len(m)
        kidx = (m + 1) // 5 - 1                      # last completed 5m bar at each minute
        valid = kidx >= 0
        kk = np.where(valid, kidx, 0)
        bd = bd.reindex(range(0, int(m.max()) // 5 + 1))
        atr = np.where(valid, bd["atr"].to_numpy()[kk], prev_atr)
        e9 = np.where(valid, bd["ema9"].to_numpy()[kk], np.nan)
        e21 = np.where(valid, bd["ema21"].to_numpy()[kk], np.nan)
        # consecutive completed 5m closes above/below VWAP (VWAP at the 5m close minute)
        pos_of = {int(mm): j for j, mm in enumerate(m)}
        ra = np.zeros(len(bd), int)
        rb = np.zeros(len(bd), int)
        a_, b_ = 0, 0
        for k5 in range(len(bd)):
            j = pos_of.get(5 * k5 + 4)
            cl = bd["c"].iloc[k5]
            if j is not None and cl == cl:
                if cl > vwap[j]:
                    a_, b_ = a_ + 1, 0
                elif cl < vwap[j]:
                    a_, b_ = 0, b_ + 1
            ra[k5], rb[k5] = a_, b_
        above = np.where(valid, ra[kk], 0)
        below = np.where(valid, rb[kk], 0)
        last_atr = bd["atr"].dropna()
        if len(last_atr):
            prev_atr = float(last_atr.iloc[-1])
        p = pm.loc[d] if d in pm.index else None
        days.append(dict(date=d, ts=day.index.to_numpy(), m=m, o=o, h=h, l=l, c=c, vwap=vwap,
                         atr=np.minimum(atr, c * 0.03), e9=e9, e21=e21, above=above, below=below,
                         pmh=float(p.pmh) if p is not None else np.nan,
                         pml=float(p.pml) if p is not None else np.nan,
                         iv=iv_tab.get(d, 0.25)))
    return days


def simulate(days, P: dict, cost: CostModel):
    start, last_entry, flat = _mod(P["start"]), _mod(P["last_entry"]), _mod(P["flat"])
    trades = []
    for D in days:
        m, o, h, l, c, vw, atr = D["m"], D["o"], D["h"], D["l"], D["c"], D["vwap"], D["atr"]
        n = len(m)
        pos = 0
        n_tr, locked = 0, False
        ext_up = ext_dn = 0.0     # max excursion from VWAP since last touch
        pm_long = pm_short = False
        for i in range(1, n):
            a = atr[i - 1]
            L = vw[i - 1]
            # ---- manage open position
            if pos:
                exit_px = reason = None
                if pos > 0:
                    if P["be_r"] and h[i - 1] >= entry + P["be_r"] * risk:
                        stop = max(stop, entry)
                    if l[i] <= stop:
                        exit_px, reason = min(o[i], stop) - P["stop_slip"], "STOP"
                    elif tgt and h[i] >= tgt:
                        exit_px, reason = max(o[i], tgt), "TARGET"
                else:
                    if P["be_r"] and l[i - 1] <= entry - P["be_r"] * risk:
                        stop = min(stop, entry)
                    if h[i] >= stop:
                        exit_px, reason = max(o[i], stop) + P["stop_slip"], "STOP"
                    elif tgt and l[i] <= tgt:
                        exit_px, reason = min(o[i], tgt), "TARGET"
                if exit_px is None and m[i] >= flat:
                    exit_px, reason = c[i], "EOD"
                if exit_px is not None:
                    trades.append(_price(D, ent_i, i, entry, exit_px, pos, risk, reason, kind, cost))
                    if trades[-1]["pnl"] <= 0 and P["stop_after_loss"]:
                        locked = True
                    pos = 0
            # ---- arm / look for entries on bar i (decided at its close)
            if not pos and not locked and n_tr < P["max_trades"] and start <= m[i] <= last_entry and a == a:
                cand = []
                lv = P["level"]
                if lv in ("vwap", "both"):
                    if ext_up >= P["ext_atr"] * a and D["above"][i - 1] >= P["k5"]:
                        cand.append((1, L, "VWAP"))
                    if ext_dn >= P["ext_atr"] * a and D["below"][i - 1] >= P["k5"]:
                        cand.append((-1, L, "VWAP"))
                if lv in ("pm", "both") and D["pmh"] == D["pmh"]:
                    if pm_long:
                        cand.append((1, D["pmh"], "PMH"))
                    if pm_short:
                        cand.append((-1, D["pml"], "PML"))
                for d_, lev, k in cand:
                    if P["ema_filter"] and not (d_ * (D["e9"][i - 1] - D["e21"][i - 1]) > 0):
                        continue
                    if d_ > 0:
                        ok = (l[i] <= lev + P["tol_atr"] * a and l[i] >= lev - P["pen_atr"] * a
                              and c[i] > lev and (c[i] > o[i] or not P["rejection"]))
                        stp = min(l[i], lev) - P["stop_buf"] * a
                    else:
                        ok = (h[i] >= lev - P["tol_atr"] * a and h[i] <= lev + P["pen_atr"] * a
                              and c[i] < lev and (c[i] < o[i] or not P["rejection"]))
                        stp = max(h[i], lev) + P["stop_buf"] * a
                    r = abs(c[i] - stp)
                    if ok and 0 < r <= P["max_risk_atr"] * a:
                        pos, entry, stop, risk, ent_i, kind = d_, c[i], stp, r, i, k
                        tgt = entry + d_ * P["target_r"] * r if P["target_r"] else None
                        n_tr += 1
                        if k == "PMH":
                            pm_long = False
                        if k == "PML":
                            pm_short = False
                        break
            # ---- update level state with bar i
            if l[i] <= vw[i]:
                ext_up = 0.0
            else:
                ext_up = max(ext_up, h[i] - vw[i])
            if h[i] >= vw[i]:
                ext_dn = 0.0
            else:
                ext_dn = max(ext_dn, vw[i] - l[i])
            if (m[i] + 1) % 5 == 0 and a == a and D["pmh"] == D["pmh"]:
                # completed 5m close beyond the premarket level arms a PM retest
                c5 = c[i]
                if c5 > D["pmh"] + 0.1 * a and not pos:
                    pm_long = True
                if c5 < D["pml"] - 0.1 * a and not pos:
                    pm_short = True
        if pos:  # safety: close at last bar
            trades.append(_price(D, ent_i, n - 1, entry, c[-1], pos, risk, "EOD", kind, cost))
    return pd.DataFrame(trades)


def _price(D, i0, i1, entry, exit_px, pos, risk, reason, kind, cost):
    t0 = pd.Timestamp(D["ts"][i0]) + pd.Timedelta(minutes=1)
    t1 = pd.Timestamp(D["ts"][i1]) + pd.Timedelta(minutes=1)
    con = choose_contract(entry, pos > 0, D["iv"], mode="itm", ts=t0)
    m0, m1 = con.mid(entry, t0), con.mid(exit_px, t1)
    fill_in, fill_out = cost.buy_fill(m0), cost.sell_fill(m1)
    pnl = (fill_out - fill_in) * 100.0 - 2 * cost.fee_per_contract
    dlt = abs(con.delta(entry, t0))
    risk_usd = risk * dlt * 100.0
    return dict(date=D["date"], entry_time=str(D["ts"][i0])[:16], exit_time=str(D["ts"][i1])[:16],
                dir="LONG" if pos > 0 else "SHORT", level=kind, entry=round(entry, 2),
                exit=round(exit_px, 2), risk_pts=round(risk, 3), reason=reason,
                pts=round((exit_px - entry) * pos, 3), r_under=round((exit_px - entry) * pos / risk, 2),
                pnl=round(pnl, 2), frictionless=round((m1 - m0) * 100.0, 2),
                r_net=round(pnl / risk_usd, 2) if risk_usd > 0 else 0.0, risk_usd=round(risk_usd, 1))


def stats(t: pd.DataFrame) -> dict:
    if t is None or t.empty:
        return dict(trades=0)
    gl = -t.pnl[t.pnl <= 0].sum()
    eq = t.pnl.cumsum()
    return dict(trades=len(t), win=round((t.pnl > 0).mean() * 100, 1),
                net=round(t.pnl.sum()), frictionless=round(t.frictionless.sum()),
                exp=round(t.pnl.mean(), 1), r_net=round(t.r_net.mean(), 3),
                r_under=round(t.r_under.mean(), 3),
                pf=round(t.pnl[t.pnl > 0].sum() / gl, 2) if gl > 0 else None,
                maxdd=round((eq - eq.cummax()).min()),
                stops=round((t.reason == "STOP").mean() * 100, 1),
                avg_risk_usd=round(t.risk_usd.mean(), 1))


def _init(symbols, data_dir):
    for s in symbols:
        _DAYS[s] = prepare(s, data_dir)


def _run(P):
    cost = CostModel()
    out = []
    for s, days in _DAYS.items():
        t = simulate(days, P, cost)
        if not t.empty:
            t["symbol"] = s
            out.append(t)
    return P, (pd.concat(out) if out else pd.DataFrame())


def split_stats(t, split):
    if t.empty:
        return {}, {}, {}
    d = pd.to_datetime(t.date)
    return stats(t), stats(t[d < split]), stats(t[d >= split])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    ap.add_argument("--data-dir", default="data/history_long")
    ap.add_argument("--split", default="2024-01-01")
    ap.add_argument("--one", nargs="*", default=None, help="run one config: key=value ...")
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args()
    split = pd.Timestamp(args.split)
    out_dir = ROOT / "reports" / "retest"
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.one is not None:
        P = dict(DEFAULT)
        for kv in args.one:
            k, v = kv.split("=", 1)
            P[k] = type(DEFAULT[k])(v) if not isinstance(DEFAULT[k], bool) else v.lower() == "true"
        _init(args.symbols, args.data_dir)
        _, t = _run(P)
        a, i, o = split_stats(t, split)
        print(json.dumps(dict(config=P, all=a, IN=i, OUT=o), indent=1))
        if not t.empty:
            d = pd.to_datetime(t.date)
            for y, g in t.groupby(d.dt.year):
                print(y, json.dumps(stats(g)))
            for k, g in t.groupby(["symbol", "level", "dir"]):
                print(k, json.dumps(stats(g)))
            t.to_csv(out_dir / "trades_one.csv", index=False)
        return

    grid = dict(level=["vwap", "pm", "both"], stop_buf=[0.1, 0.25, 0.5], target_r=[1.0, 1.5, 2.0, 3.0, 0.0],
                be_r=[0.0, 1.0], ema_filter=[True, False])
    configs = [dict(DEFAULT, **dict(zip(grid, vals))) for vals in itertools.product(*grid.values())]
    rows = []
    with ProcessPoolExecutor(args.workers, initializer=_init, initargs=(args.symbols, args.data_dir)) as ex:
        for P, t in ex.map(_run, configs):
            a, i, o = split_stats(t, split)
            row = {k: P[k] for k in grid}
            for tag, s in (("all", a), ("in", i), ("out", o)):
                for k in ("trades", "win", "net", "frictionless", "r_net", "pf", "maxdd", "stops"):
                    row[f"{tag}_{k}"] = s.get(k)
            rows.append(row)
    res = pd.DataFrame(rows).sort_values("in_net", ascending=False)
    res.to_csv(out_dir / "sweep.csv", index=False)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 40)
    cols = list(grid) + ["in_trades", "in_win", "in_net", "in_frictionless", "in_r_net", "out_trades",
                         "out_win", "out_net", "out_frictionless", "out_r_net", "out_pf", "all_maxdd"]
    print("TOP 15 BY IN-SAMPLE NET (per 1 contract):")
    print(res[cols].head(15).to_string(index=False))
    print("\nBOTTOM 5:")
    print(res[cols].tail(5).to_string(index=False))
    print(f"\nconfigs: {len(res)}  profitable IN: {(res.in_net > 0).sum()}  profitable OUT: {(res.out_net > 0).sum()}"
          f"  profitable both: {((res.in_net > 0) & (res.out_net > 0)).sum()}")
    print(f"frictionless profitable OUT: {(res.out_frictionless > 0).sum()}")


if __name__ == "__main__":
    main()
