"""Order-book analytics used for *execution*, not for the entry signal.

The research (Cont-Kukanov-Stoikov 2014; Gould-Bonart 2016; Kolm et al. 2023)
shows that book/queue imbalance predicts only the next tick or few seconds.
That is too short to pay for a futures round trip, but it is enough to decide
*how* to enter: rest a passive limit when the queue leans our way, otherwise
cross the spread. The book also gates entries on liquidity (spread, depth).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass(frozen=True)
class Level:
    price: float
    size: float


@dataclass(frozen=True)
class BookSnapshot:
    bids: tuple[Level, ...]   # best first
    asks: tuple[Level, ...]   # best first

    @classmethod
    def from_lists(cls, bids: Sequence[tuple[float, float]], asks: Sequence[tuple[float, float]]):
        b = tuple(sorted((Level(float(p), float(s)) for p, s in bids), key=lambda x: -x.price))
        a = tuple(sorted((Level(float(p), float(s)) for p, s in asks), key=lambda x: x.price))
        return cls(b, a)

    @property
    def valid(self) -> bool:
        return bool(self.bids and self.asks and self.asks[0].price > self.bids[0].price)

    @property
    def best_bid(self) -> float:
        return self.bids[0].price

    @property
    def best_ask(self) -> float:
        return self.asks[0].price

    @property
    def mid(self) -> float:
        return (self.best_bid + self.best_ask) / 2

    def spread_ticks(self, tick: float) -> float:
        return round((self.best_ask - self.best_bid) / tick, 6)

    def depth(self, side: str, levels: int = 5) -> float:
        book = self.bids if side == "bid" else self.asks
        return sum(lv.size for lv in book[:levels])

    def imbalance(self, levels: int = 1) -> float:
        """(bid size - ask size) / total over the top ``levels``; +1 = all bids."""
        b, a = self.depth("bid", levels), self.depth("ask", levels)
        return 0.0 if b + a == 0 else (b - a) / (b + a)


@dataclass(frozen=True)
class ExecutionParams:
    max_spread_ticks: float = 2.0
    min_depth_multiple: float = 3.0     # opposing top-5 depth >= qty * this
    passive_imbalance: float = 0.3      # rest at our touch when |I| >= this, in our favour
    passive_wait_s: float = 15.0
    cross_slippage_ticks: int = 2       # marketable limit: touch + N ticks
    liquidity_wait_s: float = 20.0      # how long an entry may wait for the gate


@dataclass(frozen=True)
class EntryPlan:
    ok: bool
    passive: bool = False
    limit_price: Optional[float] = None
    reason: str = ""


def liquidity_check(book: BookSnapshot, side: int, qty: int, tick: float,
                    p: ExecutionParams) -> tuple[bool, str]:
    if not book.valid:
        return False, "no valid two-sided book"
    spread = book.spread_ticks(tick)
    if spread > p.max_spread_ticks:
        return False, f"spread {spread:g} ticks > {p.max_spread_ticks:g}"
    opposing = book.depth("ask" if side > 0 else "bid", 5)
    if opposing < qty * p.min_depth_multiple:
        return False, f"opposing top-5 depth {opposing:g} < {qty * p.min_depth_multiple:g}"
    return True, f"spread {spread:g}t depth {opposing:g}"


def plan_entry(book: BookSnapshot, side: int, qty: int, tick: float, p: ExecutionParams) -> EntryPlan:
    """Passive at our touch when the queue favours us, else a marketable limit."""
    ok, why = liquidity_check(book, side, qty, tick, p)
    if not ok:
        return EntryPlan(False, reason=why)
    imb = book.imbalance(1)
    favourable = imb * side >= p.passive_imbalance
    if favourable and book.spread_ticks(tick) >= 1:
        price = book.best_bid if side > 0 else book.best_ask
        return EntryPlan(True, True, price, f"{why}, imbalance {imb:+.2f} -> passive")
    return EntryPlan(True, False, marketable_price(book, side, tick, p.cross_slippage_ticks),
                     f"{why}, imbalance {imb:+.2f} -> cross")


def marketable_price(book: BookSnapshot, side: int, tick: float, slippage_ticks: int) -> float:
    """Limit that crosses the spread with a bounded slippage allowance."""
    if side > 0:
        return book.best_ask + slippage_ticks * tick
    return book.best_bid - slippage_ticks * tick


def still_favourable(book: BookSnapshot, side: int, p: ExecutionParams) -> bool:
    return book.valid and book.imbalance(1) * side > -p.passive_imbalance
