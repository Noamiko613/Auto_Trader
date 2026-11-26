"""Black-Scholes option pricing + realistic fill costs for replay backtests.

The live engine's dry-run P&L is ``delta x points`` with no spread, no theta and
no gamma. That overstates small wins and hides the real cost of trading
options. This model prices the actual contract the executor would choose
(1.5% ITM, next-trading-day expiry in ``itm`` mode) and charges the spread on
every fill (buy at ask, sell at bid) plus per-contract fees.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

RISK_FREE = 0.04
MIN_PER_YEAR = 390.0 * 252.0


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S: float, K: float, T: float, iv: float, is_call: bool) -> float:
    if T <= 1e-9:
        return max(0.0, S - K) if is_call else max(0.0, K - S)
    sig = max(iv, 0.01) * math.sqrt(T)
    d1 = (math.log(S / K) + (RISK_FREE + 0.5 * iv * iv) * T) / sig
    d2 = d1 - sig
    if is_call:
        return S * _ncdf(d1) - K * math.exp(-RISK_FREE * T) * _ncdf(d2)
    return K * math.exp(-RISK_FREE * T) * _ncdf(-d2) - S * _ncdf(-d1)


def bs_delta(S: float, K: float, T: float, iv: float, is_call: bool) -> float:
    if T <= 1e-9:
        return (1.0 if S > K else 0.0) if is_call else (-1.0 if S < K else 0.0)
    sig = max(iv, 0.01) * math.sqrt(T)
    d1 = (math.log(S / K) + (RISK_FREE + 0.5 * iv * iv) * T) / sig
    return _ncdf(d1) if is_call else _ncdf(d1) - 1.0


@dataclass
class CostModel:
    spread_pct: float = 0.0075   # executor cap: 0.75% of mid
    min_spread: float = 0.05
    max_spread: float = 0.15     # executor cap: $0.15
    fee_per_contract: float = 0.03  # Alpaca regulatory/ORF fees per side (approx)
    slippage: float = 0.0        # extra $/contract beyond the touch

    def spread(self, mid: float) -> float:
        return min(self.max_spread, max(self.min_spread, self.spread_pct * mid))

    def buy_fill(self, mid: float) -> float:
        return mid + self.spread(mid) / 2.0 + self.slippage

    def sell_fill(self, mid: float) -> float:
        return max(0.01, mid - self.spread(mid) / 2.0 - self.slippage)


@dataclass
class Contract:
    strike: float
    is_call: bool
    expiry_minutes_after_today_close: float  # 0 = 0DTE, 390 = 1DTE, ...
    iv: float

    def minutes_to_expiry(self, ts: pd.Timestamp) -> float:
        close = ts.normalize() + pd.Timedelta(hours=16)
        left_today = max(0.0, (close - ts).total_seconds() / 60.0)
        return left_today + self.expiry_minutes_after_today_close

    def mid(self, S: float, ts: pd.Timestamp) -> float:
        T = self.minutes_to_expiry(ts) / MIN_PER_YEAR
        return bs_price(S, self.strike, T, self.iv, self.is_call)

    def delta(self, S: float, ts: pd.Timestamp) -> float:
        T = self.minutes_to_expiry(ts) / MIN_PER_YEAR
        return bs_delta(S, self.strike, T, self.iv, self.is_call)


def strike_increment(price: float) -> float:
    if price >= 200:
        return 1.0
    if price >= 25:
        return 0.5
    return 0.5


def choose_contract(
    S: float,
    is_call: bool,
    iv: float,
    mode: str = "itm",
    itm_pct: float = 0.015,
    target_delta: float | None = None,
    ts: pd.Timestamp | None = None,
) -> Contract:
    """Mirror AlpacaOptionsExecutor.find_best_option_contract strike/expiry."""
    mode = mode.lower()
    if mode == "0dte":
        exp_after, offset = 0.0, 0.0
    elif mode == "1dte":
        exp_after, offset = 390.0, 0.0
    elif mode.endswith("dte") and mode[:-3].isdigit():
        exp_after, offset = 390.0 * int(mode[:-3]), 0.0
    else:  # itm: next trading day, 1.5% ITM
        exp_after, offset = 390.0, itm_pct
    inc = strike_increment(S)
    if target_delta is not None and ts is not None:
        # Walk strikes to the one closest to the requested |delta|.
        best = None
        k0 = round(S / inc) * inc
        for i in range(-60, 61):
            k = k0 + i * inc
            if k <= 0:
                continue
            c = Contract(k, is_call, exp_after, iv)
            d = abs(c.delta(S, ts))
            if best is None or abs(d - target_delta) < best[0]:
                best = (abs(d - target_delta), c)
        return best[1]
    raw = S * (1.0 - offset) if is_call else S * (1.0 + offset)
    strike = round(raw / inc) * inc
    return Contract(strike, is_call, exp_after, iv)


def daily_iv_table(df_1m: pd.DataFrame, lookback: int = 20, premium: float = 1.15,
                   floor: float = 0.12) -> dict:
    """Implied-vol proxy per session date: trailing realized close-to-close vol."""
    idx = pd.DatetimeIndex(df_1m.index)
    mins = idx.hour * 60 + idx.minute
    rth = df_1m[(mins >= 570) & (mins < 960)]
    closes = rth["close"].groupby(pd.DatetimeIndex(rth.index).date).last()
    rets = (closes / closes.shift(1)).apply(lambda x: math.log(x) if x and x > 0 else float("nan"))
    vol = rets.rolling(lookback, min_periods=5).std().shift(1) * math.sqrt(252.0) * premium
    out = {}
    for d, v in vol.items():
        out[d] = float(v) if v == v else 0.25
        out[d] = max(floor, out[d])
    return out
