"""IBS mean-reversion strategy (daily swing, decided just before the close).

Why this strategy
-----------------
A one-year replay of the premarket-retest options bot was breakeven after
option costs, and the published intraday strategies (5m ORB, noise-area
momentum) lost money after costs over the same year. The one family with
replicated, post-publication evidence is daily mean reversion on index ETFs,
specifically the Internal Bar Strength effect (Pagonidis 2013; independent
QQQ replications show Sharpe ~1.1 after 2014).

Rules (per signal symbol, e.g. QQQ / IWM)
-----------------------------------------
* IBS = (close - low) / (high - low) of the *current* regular session.
* ENTRY at the close when IBS < ``entry_ibs`` (default 0.10).
* EXIT at the close when IBS > ``exit_ibs`` (0.80) OR the close is above the
  prior session's high.
* Optional ``max_hold_days`` time stop (0 = none).
* The decision is made a few minutes before 16:00 ET from the session's bars
  so far; the order fills at/near the closing price.
* Capital is split equally across symbols with an active position/signal, and
  each signal symbol can be traded through a leveraged vehicle
  (QQQ -> TQQQ, IWM -> TNA, SPY -> UPRO) or the ETF itself.

Backtest (tools/backtest_ibs.py, decision at 15:58 from 1-minute bars,
3-5 bps costs): see reports/ibs_backtest.md.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Dict, List, Optional

LEVERAGED_VEHICLE = {"QQQ": "TQQQ", "IWM": "TNA", "SPY": "UPRO"}


@dataclass
class IBSConfig:
    symbols: List[str] = field(default_factory=lambda: ["QQQ", "IWM"])
    entry_ibs: float = 0.10
    exit_ibs: float = 0.80
    exit_above_prior_high: bool = True
    max_hold_days: int = 0
    vehicle: str = "3x"          # "1x" trade the ETF, "3x" trade its 3x ETF
    gross_exposure: float = 1.0  # fraction of equity deployed across all positions
    decision_time: dt.time = dt.time(15, 58)
    max_drawdown_halt: float = 0.0  # >0: stop opening new trades below this DD from peak

    def vehicle_for(self, symbol: str) -> str:
        if self.vehicle == "3x":
            return LEVERAGED_VEHICLE.get(symbol, symbol)
        return symbol


@dataclass
class SessionSnapshot:
    """The current session's OHLC so far plus the prior session's high."""
    high: float
    low: float
    close: float
    prior_high: Optional[float]


def ibs(high: float, low: float, close: float) -> float:
    rng = high - low
    if rng <= 0:
        return 0.5
    return min(1.0, max(0.0, (close - low) / rng))


def entry_signal(snap: SessionSnapshot, cfg: IBSConfig) -> bool:
    return ibs(snap.high, snap.low, snap.close) < cfg.entry_ibs


def exit_signal(snap: SessionSnapshot, cfg: IBSConfig, held_days: int = 0) -> bool:
    if ibs(snap.high, snap.low, snap.close) > cfg.exit_ibs:
        return True
    if cfg.exit_above_prior_high and snap.prior_high is not None and snap.close > snap.prior_high:
        return True
    if cfg.max_hold_days and held_days >= cfg.max_hold_days:
        return True
    return False


def decide(
    snapshots: Dict[str, SessionSnapshot],
    holding: Dict[str, int],
    cfg: IBSConfig,
    halted: bool = False,
) -> Dict[str, List[str]]:
    """Return {"exit": [...], "enter": [...], "hold": [...]} signal symbols.

    ``holding`` maps signal symbol -> trading days held so far (only symbols
    currently held). A symbol is never entered and exited on the same day.
    When ``halted`` (drawdown kill-switch), exits still run but no entries.
    """
    exits, enters, holds = [], [], []
    for sym in cfg.symbols:
        snap = snapshots.get(sym)
        if snap is None:
            if sym in holding:
                holds.append(sym)
            continue
        if sym in holding:
            if exit_signal(snap, cfg, holding[sym]):
                exits.append(sym)
            else:
                holds.append(sym)
        elif not halted and entry_signal(snap, cfg):
            enters.append(sym)
    return {"exit": exits, "enter": enters, "hold": holds}


def target_weights(decision: Dict[str, List[str]], cfg: IBSConfig) -> Dict[str, float]:
    """Equal split of ``gross_exposure`` across positions open after today."""
    active = decision["hold"] + decision["enter"]
    if not active:
        return {}
    w = cfg.gross_exposure / len(active)
    return {s: w for s in active}
