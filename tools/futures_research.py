"""Free-data research for the futures intraday-momentum strategy.

Data (no purchase):
  * QQQ 1m bars 2020-2026 in data/history_long/QQQ_1m.csv as the MNQ proxy
    (same index, RTH close at 16:00 ET).
  * Yahoo GC=F / CL=F 60m bars (~2.4 years) and 5m bars (~60 days).

Signal (Gao-Han-Li-Zhou 2018; Baltussen-Da-Lammers-Martens 2021):
  r_rod = P(signal) / P(prior day's exit time) - 1. Trade sign(r_rod) from the
  signal time to the exit time. Optional filters: minimum |r_rod| in units of
  its trailing stdev, day volume above its trailing average.

Costs are charged per round trip in price units of the underlying:
  MNQ  1 tick slip per side (0.25 pt) + $1.24 fees / $2 per pt  -> 1.12 NQ pts
  MGC  1 tick (0.10) per side + $1.24 / $10 per $1               -> $0.324/oz
  MCL  1 tick (0.01) per side + $1.24 / $100 per $1              -> $0.0324/bbl

Run:  python tools/futures_research.py
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
NQ_PER_QQQ = 41.0  # NQ index level / QQQ price, close enough for cost scaling


def stats(name: str, r: pd.Series) -> dict:
    r = r.dropna()
    if r.empty:
        return {"set": name, "n": 0}
    sd = r.std()
    return {
        "set": name,
        "n": len(r),
        "mean_bp": round(r.mean() * 1e4, 2),
        "hit": round((r > 0).mean(), 3),
        "sharpe_ann": round(r.mean() / sd * math.sqrt(252), 2) if sd > 0 else float("nan"),
        "t": round(r.mean() / sd * math.sqrt(len(r)), 2) if sd > 0 else float("nan"),
        "total_bp": round(r.sum() * 1e4, 0),
    }


def session_table(bars: pd.DataFrame, signal: str, exit_: str, early: str | None,
                  vol_start: str) -> pd.DataFrame:
    """One row per date with prices at fixed ET clock times (bar *close* at t-1 bar)."""
    bars = bars.copy()
    bars["date"] = bars.index.date
    rows = []
    for d, g in bars.groupby("date"):
        g = g.sort_index()

        def px(t: str):
            ts = pd.Timestamp(f"{d} {t}")
            sub = g[g.index < ts]
            if sub.empty or (ts - sub.index[-1]) > pd.Timedelta(minutes=65):
                return np.nan
            return float(sub["close"].iloc[-1])

        vol_mask = (g.index >= pd.Timestamp(f"{d} {vol_start}")) & (g.index < pd.Timestamp(f"{d} {signal}"))
        rows.append({
            "date": pd.Timestamp(d),
            "p_early": px(early) if early else np.nan,
            "p_sig": px(signal),
            "p_exit": px(exit_),
            "vol": float(g.loc[vol_mask, "volume"].sum()),
        })
    t = pd.DataFrame(rows).set_index("date").dropna(subset=["p_sig", "p_exit"])
    t["p_anchor"] = t["p_exit"].shift(1)
    t["r_rod"] = t["p_sig"] / t["p_anchor"] - 1
    t["r_early"] = t["p_early"] / t["p_anchor"] - 1
    t["r_last"] = t["p_exit"] / t["p_sig"] - 1
    t["rod_sd"] = t["r_rod"].rolling(20).std().shift(1)
    t["vol_avg"] = t["vol"].rolling(20).mean().shift(1)
    return t.dropna(subset=["r_rod"])


def evaluate(label: str, t: pd.DataFrame, cost_frac: pd.Series, split: str | None = None):
    pos = np.sign(t["r_rod"])
    gross = pos * t["r_last"]
    net = gross - cost_frac
    sets = {
        "all gross": gross,
        "all net": net,
        "agree w/ first-30m (net)": net[np.sign(t["r_early"]) == pos],
        "|r_rod|>0.5sd (net)": net[t["r_rod"].abs() > 0.5 * t["rod_sd"]],
        "|r_rod|>1.0sd (net)": net[t["r_rod"].abs() > 1.0 * t["rod_sd"]],
        "vol>avg (net)": net[t["vol"] > t["vol_avg"]],
        "vol>avg & |r|>0.5sd (net)": net[(t["vol"] > t["vol_avg"]) & (t["r_rod"].abs() > 0.5 * t["rod_sd"])],
    }
    print(f"\n=== {label}  ({t.index[0].date()} .. {t.index[-1].date()}) "
          f"cost ~{cost_frac.mean() * 1e4:.2f} bp/round trip")
    out = []
    for k, s in sets.items():
        out.append(stats(k, s))
        if split:
            out.append(stats(f"  {k} <{split}", s[s.index < split]))
            out.append(stats(f"  {k} >={split}", s[s.index >= split]))
    print(pd.DataFrame(out).to_string(index=False))


def load_qqq() -> pd.DataFrame:
    df = pd.read_csv(ROOT / "data/history_long/QQQ_1m.csv", parse_dates=["timestamp"])
    df = df.set_index("timestamp")
    t = df.index.time
    return df[(t >= pd.Timestamp("09:30").time()) & (t < pd.Timestamp("16:00").time())]


def load_yahoo(ticker: str, interval: str, period: str) -> pd.DataFrame:
    import yfinance as yf

    d = yf.download(ticker, interval=interval, period=period, progress=False, prepost=True)
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    d = d.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]]
    d.index = d.index.tz_convert("America/New_York").tz_localize(None)
    # Yahoo stamps bars by their start; shift to end so "bar close before t" is exact.
    step = pd.Timedelta(interval.replace("m", "min"))
    d.index = d.index + step - pd.Timedelta(seconds=1)
    return d


def noise_area(bars: pd.DataFrame, cost_pts: float, lookback: int = 14, *, open_hm=(9, 30),
               session_min: int = 390, bar_min: int = 1, check_min: int = 30,
               cost_scale: float = NQ_PER_QQQ) -> pd.Series:
    """Zarattini-Aziz-Barbon noise-area momentum, one unit, daily net return.

    ``bars`` are stamped at bar *start*. Bands from the session open; checks
    only on bars ending at multiples of ``check_min`` after the open (first at
    +30m); trailing stop max(UB, VWAP) long / min(LB, VWAP) short; flat on the
    last session bar. Cost per round trip = cost_pts / (price * cost_scale).
    """
    df = bars.copy()
    df["mod"] = (df.index.hour * 60 + df.index.minute) - (open_hm[0] * 60 + open_hm[1])
    df = df[(df["mod"] >= 0) & (df["mod"] < session_min)]
    df["date"] = df.index.date
    opens = df.groupby("date")["open"].first()
    closes = df.groupby("date")["close"].last()
    df["move"] = (df["close"] / df["date"].map(opens) - 1).abs()
    mv = df.pivot_table(index="date", columns="mod", values="move")
    sigma = mv.rolling(lookback, min_periods=lookback).mean().shift(1)
    prev_close = closes.shift(1)
    cost = lambda px: cost_pts / (px * cost_scale)
    out = {}
    for d, g in df.groupby("date"):
        if pd.isna(prev_close.get(d)) or sigma.loc[d].isna().all():
            continue
        o, pc = opens[d], prev_close[d]
        hi_ref, lo_ref = max(o, pc), min(o, pc)
        tp = (g["high"] + g["low"] + g["close"]) / 3
        vwap = (tp * g["volume"]).cumsum() / g["volume"].cumsum().replace(0, np.nan)
        pos, entry, pnl = 0, 0.0, 0.0
        for ts, row in g.iterrows():
            end = row["mod"] + bar_min
            if end >= session_min:
                break
            if end < 30 or end % check_min:
                continue
            s = sigma.loc[d].get(row["mod"], np.nan)
            if pd.isna(s):
                continue
            ub, lb, c = hi_ref * (1 + s), lo_ref * (1 - s), row["close"]
            vw = vwap.loc[ts] if not pd.isna(vwap.loc[ts]) else c
            if pos == 1 and c < max(ub, vw):
                pnl += c / entry - 1 - cost(c); pos = 0
            elif pos == -1 and c > min(lb, vw):
                pnl += entry / c - 1 - cost(c); pos = 0
            if pos == 0 and c > ub:
                pos, entry = 1, c
            elif pos == 0 and c < lb:
                pos, entry = -1, c
        if pos:
            c = g["close"].iloc[-1]
            pnl += (c / entry - 1 if pos == 1 else entry / c - 1) - cost(c)
        out[pd.Timestamp(d)] = pnl
    return pd.Series(out)


def by_year(name: str, r: pd.Series):
    print(f"\n--- {name} by year")
    print(pd.DataFrame([stats(str(y), r[r.index.year == y]) for y in sorted(set(r.index.year))]).to_string(index=False))


def main():
    pd.set_option("display.width", 200)

    qqq = load_qqq()
    t = session_table(qqq, signal="15:30", exit_="16:00", early="10:00", vol_start="09:30")
    cost = 1.12 / (t["p_sig"] * NQ_PER_QQQ)
    evaluate("NQ proxy (QQQ 1m): signal 15:30, exit 16:00", t, cost, split="2023-01-01")
    by_year("last-half-hour momentum net", np.sign(t["r_rod"]) * t["r_last"] - cost)

    na = noise_area(qqq, cost_pts=1.12)
    na = na[na.index >= qqq.index[0] + pd.Timedelta(days=21)]
    print("\n=== Noise-area momentum on NQ proxy, futures costs (1.12 NQ pts/round trip)")
    print(pd.DataFrame([stats("all net", na), stats("<2023", na[na.index < "2023-01-01"]),
                        stats(">=2023", na[na.index >= "2023-01-01"])]).to_string(index=False))
    by_year("noise-area net", na)

    # MNQ/NQ trade nearly 24h; a 15:30-16:00 hold also fits futures RTH.
    for tk, sig, ex, unit_cost in [("GC=F", "13:00", "13:30", 0.324), ("CL=F", "14:00", "14:30", 0.0324)]:
        try:
            b5 = load_yahoo(tk, "5m", "60d")
            t5 = session_table(b5, sig, ex, None, "08:20" if tk == "GC=F" else "09:00")
            evaluate(f"{tk} 5m exact: signal {sig}, exit {ex}", t5, unit_cost / t5["p_sig"])
            b60 = load_yahoo(tk, "60m", "730d")
            hs, he = f"{int(sig[:2])}:00", f"{int(sig[:2]) + 1}:00"
            t60 = session_table(b60, hs, he, None, "08:00" if tk == "GC=F" else "09:00")
            evaluate(f"{tk} 60m approx: signal {hs}, exit {he}", t60, unit_cost / t60["p_sig"],
                     split="2025-07-01")
        except Exception as exc:  # network / Yahoo hiccup
            print(f"{tk}: skipped ({exc})")


if __name__ == "__main__":
    main()
