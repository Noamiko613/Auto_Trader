"""Daily-bar strategy lab: fast, honest backtests with costs and an IS/OOS split.

Execution model (matches what Alpaca can do):
  * signals use the completed daily bar of day t; orders fill at day t's close
    (market-on-close / last-minute order) unless a strategy says "next open".
  * cost per side = ``cost_bps`` (spread + slippage), charged on every entry
    and exit. Default 3 bps for 1x ETFs, 5 bps for 3x ETFs and single stocks.
  * signal symbol can differ from traded symbol (e.g. QQQ signal -> TQQQ fill).

Every strategy returns a daily *target weight* series w_t in [-1, 1] decided
at the close of t, held over (t, t+1]. Portfolio return = sum of weight x
traded-asset close-to-close return - turnover x cost.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DAILY = ROOT / "data" / "daily"

LEVERED = {"TQQQ", "SQQQ", "UPRO", "SPXL", "SOXL", "TNA", "UVXY", "SVXY"}


def load(sym: str) -> pd.DataFrame:
    df = pd.read_csv(DAILY / f"{sym.replace('/', '-')}_1d.csv", index_col=0, parse_dates=True)
    df.index = pd.DatetimeIndex(df.index).normalize()
    return df[~df.index.duplicated(keep="last")].sort_index()


# ─── indicators ───

def rsi(close: pd.Series, n: int) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def ibs(df: pd.DataFrame) -> pd.Series:
    rng = (df.high - df.low).replace(0, np.nan)
    return ((df.close - df.low) / rng).fillna(0.5)


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


# ─── generic stateful position builder ───

def state_machine(index, enter: pd.Series, exit_: pd.Series, max_hold: int = 0,
                  side: float = 1.0) -> pd.Series:
    """Hold ``side`` from an enter close until an exit close (or max_hold days)."""
    w = np.zeros(len(index))
    pos, held = 0.0, 0
    en, ex = enter.reindex(index).fillna(False).values, exit_.reindex(index).fillna(False).values
    for i in range(len(index)):
        if pos != 0:
            held += 1
            if ex[i] or (max_hold and held >= max_hold):
                pos, held = 0.0, 0
        if pos == 0 and en[i]:
            pos, held = side, 0
        w[i] = pos
    return pd.Series(w, index=index)


@dataclass
class Result:
    name: str
    daily: pd.Series      # net daily returns of the strategy (fraction of equity)
    weights: pd.Series
    trades: int


def run_weights(name: str, weights: pd.Series, traded: str, cost_bps: Optional[float] = None) -> Result:
    px = load(traded)
    w = weights.reindex(px.index).fillna(0.0)
    ret = px.close.pct_change().fillna(0.0)
    if cost_bps is None:
        cost_bps = 5.0 if (traded in LEVERED or traded not in {
            "SPY", "QQQ", "IWM", "DIA", "TLT", "IEF", "GLD", "SLV", "XLE", "XLF", "XLK", "XLV",
            "XLI", "XLY", "XLP", "XLU", "SMH", "EEM", "EFA", "HYG"}) else 3.0
    turnover = w.diff().abs().fillna(w.abs())
    daily = w.shift(1).fillna(0.0) * ret - turnover * cost_bps / 1e4
    entries = int(((w != 0) & (w.shift(1).fillna(0) == 0)).sum())
    return Result(name, daily, w, entries)


def combine(results: List[Result], weights: Optional[List[float]] = None, name="combo") -> Result:
    weights = weights or [1.0 / len(results)] * len(results)
    idx = results[0].daily.index
    for r in results[1:]:
        idx = idx.union(r.daily.index)
    daily = sum(r.daily.reindex(idx).fillna(0.0) * k for r, k in zip(results, weights))
    expo = sum(r.weights.reindex(idx).fillna(0.0).abs() * k for r, k in zip(results, weights))
    return Result(name, daily, expo, sum(r.trades for r in results))


def metrics(daily: pd.Series, start=None, end=None, trades=None, weights=None) -> Dict:
    d = daily
    if start:
        d = d[d.index >= pd.Timestamp(start)]
    if end:
        d = d[d.index < pd.Timestamp(end)]
    if len(d) < 20:
        return {}
    eq = (1 + d).cumprod()
    years = len(d) / 252.0
    cagr = eq.iloc[-1] ** (1 / years) - 1 if eq.iloc[-1] > 0 else -1
    vol = d.std() * math.sqrt(252)
    dd = (eq / eq.cummax() - 1).min()
    out = dict(cagr=round(cagr * 100, 1), vol=round(vol * 100, 1),
               sharpe=round(d.mean() / d.std() * math.sqrt(252), 2) if d.std() > 0 else 0,
               maxdd=round(dd * 100, 1), mar=round(cagr / abs(dd), 2) if dd < 0 else None)
    if weights is not None:
        w = weights.reindex(d.index).fillna(0)
        out["exposure"] = round(float((w != 0).mean()) * 100, 1)
        ent = int(((w != 0) & (w.shift(1).fillna(0) == 0)).sum())
        out["trades_per_yr"] = round(ent / years, 1)
        # per-trade stats
        tid = ((w != 0) & (w.shift(1).fillna(0) == 0)).cumsum().where(w.shift(1).fillna(0) != 0)
        per = d.groupby(tid).sum() if tid.notna().any() else pd.Series(dtype=float)
        if len(per):
            out["win_rate"] = round(float((per > 0).mean()) * 100, 1)
            out["avg_trade_pct"] = round(float(per.mean()) * 100, 3)
    return out


SPLIT = "2022-01-01"


def report(r: Result, split=SPLIT) -> Dict:
    return {"name": r.name,
            "ALL": metrics(r.daily, weights=r.weights),
            "IS": metrics(r.daily, end=split, weights=r.weights),
            "OOS": metrics(r.daily, start=split, weights=r.weights)}


def fmt(rep: Dict) -> str:
    def f(m):
        if not m:
            return "n/a"
        return (f"CAGR {m['cagr']:>6}% Sh {m['sharpe']:>5} DD {m['maxdd']:>6}% "
                f"tr/yr {m.get('trades_per_yr', '-'):>5} win {m.get('win_rate', '-'):>5}% "
                f"exp {m.get('exposure', '-'):>5}%")
    return (f"{rep['name']:<34} ALL: {f(rep['ALL'])}\n{'':<34}  IS: {f(rep['IS'])}\n"
            f"{'':<34} OOS: {f(rep['OOS'])}")
