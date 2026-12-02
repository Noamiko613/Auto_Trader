"""CME micro futures contract specs, front-month selection and session times.

All times are US/Eastern. Contract symbols follow Webull's format:
product code + month letter + one-digit year, e.g. ``MNQZ6`` (Dec 2026).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

MONTH_CODES = "FGHJKMNQUVXZ"  # Jan..Dec


@dataclass(frozen=True)
class FuturesSpec:
    root: str
    name: str
    tick_size: float
    tick_value: float          # USD per tick per contract
    months: str                # listed contract months used for the front month
    session_open: dt.time      # strategy session (bands, VWAP, flatten)
    session_close: dt.time
    roll_days_before_expiry: int
    validated: bool            # passed the out-of-sample backtest
    note: str = ""

    @property
    def point_value(self) -> float:
        return self.tick_value / self.tick_size

    def round_to_tick(self, price: float) -> float:
        return round(round(price / self.tick_size) * self.tick_size, 10)

    def notional(self, price: float) -> float:
        return price * self.point_value


SPECS: dict[str, FuturesSpec] = {
    "MNQ": FuturesSpec(
        root="MNQ", name="Micro E-mini Nasdaq-100", tick_size=0.25, tick_value=0.50,
        months="HMUZ", session_open=dt.time(9, 30), session_close=dt.time(16, 0),
        roll_days_before_expiry=8, validated=True,
        note="Noise-area momentum: Sharpe ~1.2 net, positive every year 2020-2026 (QQQ proxy).",
    ),
    "MGC": FuturesSpec(
        root="MGC", name="Micro Gold", tick_size=0.10, tick_value=1.00,
        months="GJMQVZ", session_open=dt.time(8, 20), session_close=dt.time(13, 30),
        roll_days_before_expiry=30, validated=False,
        note="Yahoo 60m test was flat after costs (Sharpe ~0.5, t 0.7).",
    ),
    "MCL": FuturesSpec(
        root="MCL", name="Micro WTI Crude Oil", tick_size=0.01, tick_value=1.00,
        months="FGHJKMNQUVXZ", session_open=dt.time(9, 0), session_close=dt.time(14, 30),
        roll_days_before_expiry=5, validated=False,
        note="Yahoo 60m test lost money after costs (Sharpe -0.7).",
    ),
}


def _third_friday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 15)
    return d + dt.timedelta(days=(4 - d.weekday()) % 7)


def approx_expiry(root: str, year: int, month: int) -> dt.date:
    """Approximate last trade date (good enough to decide when to roll).

    MNQ: third Friday of the contract month.
    MGC: third-last business day of the month *before* the contract month.
    MCL: ~3 business days before the 25th of the month before the contract month.
    """
    if root == "MNQ":
        return _third_friday(year, month)
    prev = dt.date(year, month, 1) - dt.timedelta(days=1)
    if root == "MGC":
        d, n = prev, 0
        while True:
            if d.weekday() < 5:
                n += 1
                if n == 3:
                    return d
            d -= dt.timedelta(days=1)
    if root == "MCL":
        d, n = dt.date(prev.year, prev.month, 25), 0
        while n < 4:
            if d.weekday() < 5:
                n += 1
            if n < 4:
                d -= dt.timedelta(days=1)
        return d
    raise KeyError(root)


def contract_symbol(root: str, year: int, month: int) -> str:
    return f"{root}{MONTH_CODES[month - 1]}{year % 10}"


def front_month(root: str, today: dt.date) -> str:
    """The contract to trade today: nearest listed month not within its roll window."""
    spec = SPECS[root]
    months = [MONTH_CODES.index(c) + 1 for c in spec.months]
    for k in range(0, 30):
        y, m = today.year + (today.month - 1 + k) // 12, (today.month - 1 + k) % 12 + 1
        if m not in months:
            continue
        exp = approx_expiry(root, y, m)
        if today <= exp - dt.timedelta(days=spec.roll_days_before_expiry):
            return contract_symbol(root, y, m)
    raise RuntimeError(f"no front month found for {root} on {today}")


def _thanksgiving(year: int) -> dt.date:
    d = dt.date(year, 11, 1)
    first_thu = d + dt.timedelta(days=(3 - d.weekday()) % 7)
    return first_thu + dt.timedelta(weeks=3)


def session_close(spec: FuturesSpec, day: dt.date) -> dt.time:
    """Strategy close for ``day``; equity-index early closes end at 13:00 ET."""
    if spec.root == "MNQ":
        early = {_thanksgiving(day.year) + dt.timedelta(days=1)}
        for m, d in ((12, 24), (7, 3)):
            x = dt.date(day.year, m, d)
            if x.weekday() < 5:
                early.add(x)
        if day in early:
            return dt.time(13, 0)
    return spec.session_close


# --------------------------------------------------------------------------- trading days
def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    return d + dt.timedelta(days=(weekday - d.weekday()) % 7, weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    d = dt.date(year + month // 12, month % 12 + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _easter(year: int) -> dt.date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return dt.date(year, month, (h + l - 7 * m + 114) % 31 + 1)


def _observed(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d


def market_holidays(year: int) -> set[dt.date]:
    """NYSE full-day closures (the RTH session the strategy trades)."""
    days = {
        _nth_weekday(year, 1, 0, 3),                 # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),                 # Presidents' Day
        _easter(year) - dt.timedelta(days=2),        # Good Friday
        _last_weekday(year, 5, 0),                   # Memorial Day
        _observed(dt.date(year, 7, 4)),              # Independence Day
        _nth_weekday(year, 9, 0, 1),                 # Labor Day
        _thanksgiving(year),                         # Thanksgiving
        _observed(dt.date(year, 12, 25)),            # Christmas
    }
    if year >= 2022:
        days.add(_observed(dt.date(year, 6, 19)))    # Juneteenth
    ny = dt.date(year, 1, 1)
    if ny.weekday() != 5:                            # a Saturday New Year is not moved to Friday
        days.add(_observed(ny))
    return days


def is_trading_day(day: dt.date) -> bool:
    return day.weekday() < 5 and day not in market_holidays(day.year)


def next_trading_day(day: dt.date) -> dt.date:
    """The first trading day strictly after ``day``."""
    d = day + dt.timedelta(days=1)
    while not is_trading_day(d):
        d += dt.timedelta(days=1)
    return d
