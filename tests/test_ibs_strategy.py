"""Tests for the IBS mean-reversion strategy and its live decision loop."""
import datetime as dt
from types import SimpleNamespace

import pytest

import run_ibs_trader as trader
from src.strategy.ibs_reversion import (
    IBSConfig,
    SessionSnapshot,
    decide,
    entry_signal,
    exit_signal,
    ibs,
    target_weights,
)


def snap(h, l, c, ph=None):
    return SessionSnapshot(high=h, low=l, close=c, prior_high=ph)


def test_ibs_math_and_flat_bar():
    assert ibs(110, 100, 101) == pytest.approx(0.1)
    assert ibs(100, 100, 100) == 0.5


def test_entry_requires_close_in_bottom_tenth():
    cfg = IBSConfig()
    assert entry_signal(snap(110, 100, 100.9), cfg)
    assert not entry_signal(snap(110, 100, 101.0), cfg)  # IBS exactly 0.10


def test_exit_on_high_ibs_or_close_above_prior_high():
    cfg = IBSConfig()
    assert exit_signal(snap(110, 100, 108.5, ph=120), cfg)       # IBS 0.85
    assert exit_signal(snap(110, 100, 105, ph=104), cfg)          # above prior high
    assert not exit_signal(snap(110, 100, 105, ph=111), cfg)
    assert exit_signal(snap(110, 100, 105, ph=111), IBSConfig(max_hold_days=3), held_days=3)


def test_decide_never_enters_and_exits_same_symbol_and_respects_halt():
    cfg = IBSConfig(symbols=["QQQ", "IWM"])
    s = {"QQQ": snap(110, 100, 100.5), "IWM": snap(50, 40, 48.5, ph=60)}
    d = decide(s, {"IWM": 2}, cfg)
    assert d == {"exit": ["IWM"], "enter": ["QQQ"], "hold": []}
    d = decide(s, {"IWM": 2}, cfg, halted=True)
    assert d["enter"] == [] and d["exit"] == ["IWM"]


def test_target_weights_split_gross_equally():
    cfg = IBSConfig(gross_exposure=0.6)
    assert target_weights({"exit": [], "enter": ["QQQ"], "hold": ["IWM"]}, cfg) == {
        "QQQ": pytest.approx(0.3), "IWM": pytest.approx(0.3)}
    assert target_weights({"exit": ["QQQ"], "enter": [], "hold": []}, cfg) == {}


def test_vehicle_mapping():
    assert IBSConfig(vehicle="3x").vehicle_for("QQQ") == "TQQQ"
    assert IBSConfig(vehicle="1x").vehicle_for("QQQ") == "QQQ"


class FakeBroker:
    def __init__(self, snaps, positions, equity=10_000.0, prices=None):
        self.snaps, self.pos, self.eq = snaps, dict(positions), equity
        self.prices = prices or {"TQQQ": 50.0, "TNA": 25.0}
        self.orders = []

    def positions(self):
        return dict(self.pos)

    def equity(self):
        return self.eq

    def snapshot(self, symbol, now):
        return self.snaps.get(symbol)

    def last_price(self, symbol):
        return self.prices[symbol]

    def market_order(self, symbol, qty, side):
        self.orders.append((side, symbol, qty))
        self.pos[symbol] = self.pos.get(symbol, 0) + (qty if side == "buy" else -qty)
        if self.pos[symbol] == 0:
            del self.pos[symbol]
        return SimpleNamespace(id=len(self.orders))

    def wait_filled(self, oid, timeout=45.0):
        return "filled"


@pytest.fixture(autouse=True)
def _quiet_log(monkeypatch, tmp_path):
    monkeypatch.setattr(trader, "LOG_PATH", tmp_path / "ibs.log")


NOW = dt.datetime(2026, 11, 24, 15, 58, tzinfo=trader.ET)


def test_live_entry_buys_vehicle_with_gross_fraction():
    cfg = IBSConfig(symbols=["QQQ"], gross_exposure=0.67)
    b = FakeBroker({"QQQ": snap(500, 490, 490.5)}, {})
    state = {"entries": {}, "peak_equity": 0.0}
    trader.run_decision(b, cfg, state, dry_run=False, now_et=NOW)
    assert b.orders == [("buy", "TQQQ", 134)]  # floor(10000*0.67/50)
    assert state["entries"]["QQQ"] == "2026-11-24"


def test_live_exit_sells_whole_position_and_clears_state():
    cfg = IBSConfig(symbols=["QQQ"])
    b = FakeBroker({"QQQ": snap(500, 490, 499, ph=495)}, {"TQQQ": 134})
    state = {"entries": {"QQQ": "2026-11-20"}, "peak_equity": 10_000.0}
    trader.run_decision(b, cfg, state, dry_run=False, now_et=NOW)
    assert b.orders == [("sell", "TQQQ", 134)]
    assert "QQQ" not in state["entries"]


def test_live_kill_switch_blocks_entries_only():
    cfg = IBSConfig(symbols=["QQQ"], max_drawdown_halt=0.35)
    b = FakeBroker({"QQQ": snap(500, 490, 490.5)}, {}, equity=6_000.0)
    state = {"entries": {}, "peak_equity": 10_000.0}
    trader.run_decision(b, cfg, state, dry_run=False, now_et=NOW)
    assert b.orders == []


def test_live_dry_run_sends_nothing():
    cfg = IBSConfig(symbols=["QQQ"])
    b = FakeBroker({"QQQ": snap(500, 490, 490.5)}, {})
    trader.run_decision(b, cfg, {"entries": {}, "peak_equity": 0.0}, dry_run=True, now_et=NOW)
    assert b.orders == []


def test_live_second_entry_rebalances_existing_position():
    cfg = IBSConfig(symbols=["QQQ", "IWM"], gross_exposure=1.0)
    b = FakeBroker({"QQQ": snap(500, 490, 494, ph=520), "IWM": snap(250, 240, 240.5)},
                   {"TQQQ": 200})
    state = {"entries": {"QQQ": "2026-11-21"}, "peak_equity": 10_000.0}
    trader.run_decision(b, cfg, state, dry_run=False, now_et=NOW)
    # QQQ held 200 x $50 = 100% -> trimmed to 50%; IWM entered with 50%.
    assert ("sell", "TQQQ", 100) in b.orders
    assert ("buy", "TNA", 200) in b.orders
