"""IBS QQQ signal traded with QQQ options — dollar backtest for a small account.

Signals: identical to the live IBS trader (decide() on a 15:58 snapshot).
Contract: at entry pick the expiry (Friday) closest to ``--dte`` calendar days
and the strike (1-dollar grid) closest to ``--delta``. Optional vertical
spread: also sell the strike closest to ``--short-delta`` (same expiry).
Pricing: Black-Scholes with implied vol = VXN close of that day (QQQ's own
30-day implied vol index) plus a simple put-skew slope, so the IV drop after a
bounce (which hurts long calls) is modelled. Fills pay half the bid/ask
spread on every leg, every side. Whole contracts only; the premium paid per
trade is ``--alloc`` x equity (skip the trade if one contract costs more than
``--max-alloc`` x equity).

  python tools/backtest_ibs_options.py --dte 30 --delta 0.70 --alloc 0.30
  python tools/backtest_ibs_options.py --dte 30 --delta 0.70 --short-delta 0.35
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
sys.path.insert(0, str(ROOT / "tools"))

from backtest_ibs import session_snapshots  # noqa: E402
from option_model import bs_delta, bs_price  # noqa: E402
from src.strategy.ibs_reversion import IBSConfig, SessionSnapshot, decide  # noqa: E402

SKEW = 0.6  # IV change per unit of ln(K/S): K 5% below spot -> +3 vol points


def iv_at(atm: float, S: float, K: float) -> float:
    return max(0.05, atm - SKEW * math.log(K / S))


def years(entry: dt.date, expiry: dt.date, minutes_left_today: float = 2.0) -> float:
    days = (expiry - entry).days
    return max(1e-6, (days + minutes_left_today / 1440.0) / 365.0)


def pick_expiry(d: dt.date, dte: int) -> dt.date:
    target = d + dt.timedelta(days=dte)
    # nearest Friday to target, never before tomorrow
    cands = [target + dt.timedelta(days=k) for k in range(-3, 4)]
    fr = [c for c in cands if c.weekday() == 4 and c > d]
    return min(fr, key=lambda c: abs((c - target).days)) if fr else target


def pick_strike(S: float, T: float, iv: float, delta: float) -> float:
    best = None
    for k in range(int(S * 0.70), int(S * 1.20) + 1):
        dlt = bs_delta(S, k, T, iv_at(iv, S, k), True)
        if best is None or abs(dlt - delta) < best[0]:
            best = (abs(dlt - delta), float(k))
    return best[1]


def spread_cost(mid: float, pct: float, lo: float, hi: float) -> float:
    return min(hi, max(lo, pct * mid))


def signal_trades(cfg: IBSConfig, snaps: pd.DataFrame, start, end):
    """Entry/exit days and 15:58 underlying prices from the live decide()."""
    trades, holding, entry = [], {}, None
    for d, row in snaps.iterrows():
        if d < pd.Timestamp(start) or d > pd.Timestamp(end):
            continue
        for s in holding:
            holding[s] += 1
        ph = row["prior_high"]
        snap = SessionSnapshot(float(row["high"]), float(row["low"]), float(row["close"]),
                               None if ph != ph else float(ph))
        dec = decide({"QQQ": snap}, holding, cfg)
        if dec["exit"]:
            trades.append(dict(entry_day=entry[0], entry_S=entry[1], exit_day=d.date(),
                               exit_S=float(row["close"]), days=holding["QQQ"]))
            holding.clear()
        if dec["enter"]:
            holding["QQQ"] = 0
            entry = (d.date(), float(row["close"]))
    return pd.DataFrame(trades)


def run(args):
    cfg = IBSConfig(symbols=["QQQ"], entry_ibs=args.entry_ibs, exit_ibs=args.exit_ibs)
    snaps = session_snapshots("QQQ", dt.time(15, 58), ROOT / args.data_dir)
    vxn = pd.read_csv(ROOT / "data" / "daily" / "VXN_1d.csv", index_col=0, parse_dates=True)["Close"]
    vxn.index = pd.DatetimeIndex(vxn.index).normalize()
    tr = signal_trades(cfg, snaps, args.start, args.end)

    equity = args.equity
    peak, max_dd = equity, 0.0
    rows = []
    for t in tr.itertuples():
        e_iv = float(vxn.asof(pd.Timestamp(t.entry_day))) / 100.0
        x_iv = float(vxn.asof(pd.Timestamp(t.exit_day))) / 100.0
        expiry = pick_expiry(t.entry_day, args.dte)
        T0 = years(t.entry_day, expiry)
        T1 = years(t.exit_day, expiry)
        K1 = pick_strike(t.entry_S, T0, e_iv, args.delta)
        legs = [(K1, +1)]
        if args.short_delta:
            K2 = pick_strike(t.entry_S, T0, e_iv, args.short_delta)
            if K2 <= K1:
                K2 = K1 + 1
            legs.append((K2, -1))

        def value(S, T, atm, side_cost):
            v, cost = 0.0, 0.0
            for K, q in legs:
                m = bs_price(S, K, T, iv_at(atm, S, K), True)
                v += q * m
                cost += spread_cost(m, args.spread_pct, args.min_spread, args.max_spread) / 2.0
            return v, cost

        mid0, c0 = value(t.entry_S, T0, e_iv, None)
        mid1, c1 = value(t.exit_S, T1, x_iv, None)
        debit = mid0 + c0                      # pay up on entry
        credit = max(0.0, mid1 - c1)           # give up on exit
        per_contract = debit * 100.0
        qty = int(math.floor(args.alloc * equity / per_contract)) if per_contract > 0 else 0
        if qty < 1 and per_contract <= args.max_alloc * equity:
            qty = 1
        if qty < 1:
            rows.append(dict(entry=str(t.entry_day), exit=str(t.exit_day), skipped=True,
                             cost_1=round(per_contract, 0), equity=round(equity, 2)))
            continue
        fees = 2 * len(legs) * qty * args.fee
        pnl = (credit - debit) * 100.0 * qty - fees
        equity += pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity / peak - 1.0)
        rows.append(dict(entry=str(t.entry_day), exit=str(t.exit_day), days=t.days, skipped=False,
                         S0=round(t.entry_S, 2), S1=round(t.exit_S, 2),
                         und_pct=round((t.exit_S / t.entry_S - 1) * 100, 2),
                         expiry=str(expiry), K=K1, K2=legs[1][0] if len(legs) > 1 else None,
                         iv0=round(e_iv, 3), iv1=round(x_iv, 3), debit=round(debit, 2),
                         credit=round(credit, 2), qty=qty, pnl=round(pnl, 2),
                         ret_on_premium_pct=round((credit / debit - 1) * 100, 1),
                         cost_drag=round((c0 + c1) * 100 * qty + fees, 2),
                         equity=round(equity, 2)))
        if equity <= 0:
            break
    return pd.DataFrame(rows), equity, max_dd


def summarize(df: pd.DataFrame, start_eq: float, end_eq: float, max_dd: float, start, end) -> dict:
    t = df[~df.skipped] if not df.empty else df
    yrs = (pd.Timestamp(end) - pd.Timestamp(start)).days / 365.25
    out = dict(start_equity=start_eq, end_equity=round(end_eq, 0),
               cagr_pct=round(((end_eq / start_eq) ** (1 / yrs) - 1) * 100, 1) if end_eq > 0 else -100,
               max_dd_pct=round(max_dd * 100, 1), trades=int(len(t)),
               skipped=int(df.skipped.sum()) if not df.empty else 0)
    if len(t):
        out.update(win_rate_pct=round(float((t.pnl > 0).mean()) * 100, 1),
                   avg_ret_on_premium_pct=round(float(t.ret_on_premium_pct.mean()), 1),
                   worst_trade_pct_of_premium=round(float(t.ret_on_premium_pct.min()), 1),
                   total_cost_drag=round(float(t.cost_drag.sum()), 0),
                   avg_contracts=round(float(t.qty.mean()), 1))
        eq = pd.Series(t.equity.values, index=pd.to_datetime(t.exit))
        yearly = {}
        prev = start_eq
        for y, v in eq.groupby(eq.index.year).last().items():
            yearly[str(y)] = round((v / prev - 1) * 100, 1)
            prev = v
        out["by_year"] = yearly
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dte", type=int, default=30)
    ap.add_argument("--delta", type=float, default=0.70)
    ap.add_argument("--short-delta", type=float, default=0.0, help="sell this delta call (vertical spread)")
    ap.add_argument("--alloc", type=float, default=0.30, help="premium per trade as fraction of equity")
    ap.add_argument("--max-alloc", type=float, default=0.50, help="allow 1 contract up to this fraction")
    ap.add_argument("--equity", type=float, default=9119.0)
    ap.add_argument("--spread-pct", type=float, default=0.006, help="full bid/ask as fraction of mid")
    ap.add_argument("--min-spread", type=float, default=0.05)
    ap.add_argument("--max-spread", type=float, default=0.40)
    ap.add_argument("--fee", type=float, default=0.03, help="per contract per leg per side")
    ap.add_argument("--entry-ibs", type=float, default=0.10)
    ap.add_argument("--exit-ibs", type=float, default=0.80)
    ap.add_argument("--start", default="2020-02-01")
    ap.add_argument("--end", default="2026-11-25")
    ap.add_argument("--data-dir", default="data/history_long")
    ap.add_argument("--tag", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    df, end_eq, mdd = run(args)
    s = summarize(df, args.equity, end_eq, mdd, args.start, args.end)
    label = (f"{args.dte}DTE d{args.delta}" + (f"/-{args.short_delta} spread" if args.short_delta else " call")
             + f" alloc {args.alloc}")
    print(json.dumps({"config": label, **s}, indent=None if args.json else 1))
    out = ROOT / "reports" / "ibs"
    out.mkdir(parents=True, exist_ok=True)
    df.to_csv(out / f"options_{args.tag or label.replace(' ', '_').replace('/', '_')}.csv", index=False)


if __name__ == "__main__":
    main()
