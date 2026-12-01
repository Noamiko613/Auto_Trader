"""Noise-area intraday momentum (Zarattini, Aziz & Barbon 2024, "Beat the Market").

One implementation shared by the live bot and the backtester, so both make
the same decisions from the same 1-minute bars.

Rules, per session (all clock times US/Eastern, bars stamped at their start):

* ``sigma[m]`` = mean over the previous ``lookback`` sessions of
  ``|close(m) / session_open - 1|`` for the bar starting ``m`` minutes after
  the open. This is the "noise area": how far price normally wanders from the
  open by that time of day.
* Bands: ``UB = max(open, prev_close) * (1 + sigma[m])`` and
  ``LB = min(open, prev_close) * (1 - sigma[m])``. Using the prior close as
  well absorbs the overnight gap.
* Decisions are taken only on bars that *end* on a ``check_every`` boundary
  (default :00 and :30), first at open + ``first_check`` minutes.
* Long: close > UB.  Short: close < LB.
* Trailing exit at a check: long exits when close < max(UB, VWAP), short when
  close > min(LB, VWAP). A position can reverse on the same check.
* Flat on the bar that ends ``flatten_before_close`` minutes before the close.
* Optional disaster stop ``disaster_stop_pct`` from entry, checked on every
  bar's high/low (the live bot also rests it at the broker).

VWAP is session-only: (H+L+C)/3 weighted by volume from the open.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence


@dataclass(frozen=True)
class Bar:
    start: dt.datetime  # ET, naive; bar covers [start, start + 1 min)
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class NoiseAreaParams:
    lookback: int = 14
    check_every: int = 30
    first_check: int = 30
    flatten_before_close: int = 1
    disaster_stop_pct: float = 0.015     # 0 disables
    sizing: str = "fixed"                # "fixed": max_contracts; "voltarget": paper's vol targeting
    target_daily_vol: float = 0.02       # voltarget: 2% daily vol target
    max_leverage: float = 4.0
    vol_lookback: int = 14


@dataclass(frozen=True)
class DayContext:
    sigma: dict[int, float]   # minute-of-session -> noise
    prev_close: float
    daily_vol: float          # stdev of daily close-to-close returns


@dataclass(frozen=True)
class Signal:
    action: str               # "ENTER" | "EXIT"
    side: int = 0             # +1 long / -1 short for ENTER
    price: float = 0.0        # reference price (bar close, or stop level)
    reason: str = ""
    upper: float = math.nan
    lower: float = math.nan
    vwap: float = math.nan


def minute_of_session(ts: dt.datetime, open_time: dt.time) -> int:
    return (ts.hour * 60 + ts.minute) - (open_time.hour * 60 + open_time.minute)


def build_context(sessions: Sequence[Sequence[Bar]], open_time: dt.time,
                  params: NoiseAreaParams) -> Optional[DayContext]:
    """Build today's context from *completed prior* sessions (oldest first).

    Returns None when there is not enough history; the caller must not trade.
    """
    sessions = [s for s in sessions if s]
    if len(sessions) < max(params.lookback, params.vol_lookback + 1):
        return None
    moves: dict[int, list[float]] = {}
    for bars in sessions[-params.lookback:]:
        day_open = bars[0].open
        for b in bars:
            m = minute_of_session(b.start, open_time)
            moves.setdefault(m, []).append(abs(b.close / day_open - 1))
    # A minute needs (nearly) a full lookback of samples. Two missing sessions
    # are tolerated so an early close (13:00) does not blank the afternoon
    # bands -- and with them the trailing exits -- for the next two weeks.
    need = max(1, params.lookback - 2)
    sigma = {m: sum(v) / len(v) for m, v in moves.items() if len(v) >= need}
    closes = [s[-1].close for s in sessions[-(params.vol_lookback + 1):]]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
    return DayContext(sigma=sigma, prev_close=sessions[-1][-1].close, daily_vol=vol)


def size_contracts(equity: float, price: float, point_value: float, daily_vol: float,
                   params: NoiseAreaParams, max_contracts: int) -> int:
    """Contracts to trade; 0 means skip.

    ``fixed``: ``max_contracts``, reduced until notional <= ``max_leverage`` x equity.
    ``voltarget``: the paper's sizing, equity x min(max_leverage, target / daily vol)
    of notional, capped by ``max_contracts``.
    """
    if equity <= 0 or price <= 0:
        return 0
    notional = price * point_value
    cap = math.floor(equity * params.max_leverage / notional)
    if params.sizing == "voltarget":
        if daily_vol <= 0:
            return 0
        lev = min(params.max_leverage, params.target_daily_vol / daily_vol)
        cap = math.floor(equity * lev / notional)
    return max(0, min(cap, max_contracts))


@dataclass
class NoiseAreaSession:
    ctx: DayContext
    params: NoiseAreaParams
    open_time: dt.time
    close_time: dt.time
    position: int = 0
    entry_price: float = 0.0
    day_open: Optional[float] = None
    _pv: float = 0.0
    _vol: float = 0.0
    last_bar: Optional[Bar] = None
    flattened: bool = False
    history: list[Signal] = field(default_factory=list)

    @property
    def close_minute(self) -> int:
        return minute_of_session(dt.datetime.combine(dt.date.today(), self.close_time), self.open_time)

    @property
    def vwap(self) -> float:
        return self._pv / self._vol if self._vol > 0 else (self.last_bar.close if self.last_bar else math.nan)

    @property
    def stop_price(self) -> Optional[float]:
        p = self.params.disaster_stop_pct
        if not self.position or p <= 0:
            return None
        return self.entry_price * (1 - p) if self.position > 0 else self.entry_price * (1 + p)

    def bands(self, minute: int) -> Optional[tuple[float, float]]:
        s = self.ctx.sigma.get(minute)
        if s is None or self.day_open is None:
            return None
        hi_ref = max(self.day_open, self.ctx.prev_close)
        lo_ref = min(self.day_open, self.ctx.prev_close)
        return hi_ref * (1 + s), lo_ref * (1 - s)

    # -- position bookkeeping (the live engine calls these after real fills) --
    def mark_entered(self, side: int, price: float) -> None:
        self.position, self.entry_price = side, price

    def mark_flat(self) -> None:
        self.position, self.entry_price = 0, 0.0

    def on_bar(self, bar: Bar) -> list[Signal]:
        """Feed one *completed* bar of today's session; returns 0-2 signals.

        Signals are applied to the session's own position immediately, so the
        backtest needs no extra bookkeeping. The live engine reverts them with
        ``mark_flat`` / ``mark_entered`` if the broker does not fill.
        """
        m = minute_of_session(bar.start, self.open_time)
        if m < 0 or m >= self.close_minute or self.flattened:
            return []
        if self.day_open is None:
            self.day_open = bar.open
        self.last_bar = bar
        tp = (bar.high + bar.low + bar.close) / 3
        self._pv += tp * bar.volume
        self._vol += bar.volume
        out: list[Signal] = []

        stop = self.stop_price
        if stop is not None:
            if self.position > 0 and bar.low <= stop:
                out.append(self._exit(min(stop, bar.open), "DISASTER_STOP"))
            elif self.position < 0 and bar.high >= stop:
                out.append(self._exit(max(stop, bar.open), "DISASTER_STOP"))

        end = m + 1
        if end >= self.close_minute - self.params.flatten_before_close:
            if self.position:
                out.append(self._exit(bar.close, "EOD_FLATTEN"))
            self.flattened = True
            return self._record(out)

        if end < self.params.first_check or end % self.params.check_every:
            return self._record(out)
        b = self.bands(m)
        if b is None:
            return self._record(out)
        ub, lb = b
        c, vw = bar.close, self.vwap
        if self.position > 0 and c < max(ub, vw):
            out.append(self._exit(c, "TRAIL_LONG", ub, lb, vw))
        elif self.position < 0 and c > min(lb, vw):
            out.append(self._exit(c, "TRAIL_SHORT", ub, lb, vw))
        if self.position == 0:
            if c > ub:
                out.append(self._enter(+1, c, ub, lb, vw))
            elif c < lb:
                out.append(self._enter(-1, c, ub, lb, vw))
        return self._record(out)

    def _exit(self, price: float, reason: str, ub=math.nan, lb=math.nan, vw=math.nan) -> Signal:
        self.mark_flat()
        return Signal("EXIT", 0, price, reason, ub, lb, vw)

    def _enter(self, side: int, price: float, ub: float, lb: float, vw: float) -> Signal:
        self.mark_entered(side, price)
        return Signal("ENTER", side, price, "ABOVE_UB" if side > 0 else "BELOW_LB", ub, lb, vw)

    def _record(self, out: list[Signal]) -> list[Signal]:
        self.history.extend(out)
        return out


def split_sessions(bars: Iterable[Bar], open_time: dt.time, close_time_for) -> dict[dt.date, list[Bar]]:
    """Group bars into sessions, keeping only bars inside [open, close)."""
    out: dict[dt.date, list[Bar]] = {}
    for b in bars:
        d = b.start.date()
        close_t = close_time_for(d)
        t = b.start.time()
        if open_time <= t < close_t:
            out.setdefault(d, []).append(b)
    for v in out.values():
        v.sort(key=lambda x: x.start)
    return out
