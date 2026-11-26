"""Regression tests for the execution fixes on feature/execution-fixes.

Covers the rules that the live logs exposed:
  * a retest must actually touch the level
  * the initial stop is always level -/+ $0.05
  * T1 trims on the bar extreme (not the close)
  * pre-T1 stops use a completed 5-minute close, wicks hold
  * an intrabar blow-through is the backup invalidation
  * loss lockout is based on total PnL / failed setup, not runner PnL
  * indicators and 5-minute bars are isolated to the current session
"""
import datetime

import pandas as pd
import pytest
from types import SimpleNamespace

from src.execution.live_engine import (
    LiveTradingEngine,
    MAX_EXTENSION_ATR,
    _normalize_bar,
    STOP_BUFFER,
)
from src.execution.alpaca_executor import AlpacaOptionsExecutor
from src.execution.trade_logger import TradeLogger
from src.strategy.state_machine import StrategyState, SetupType, TradeDirection


def make_engine(tmp_path, messages=None, **kwargs):
    msgs = messages if messages is not None else []
    engine = LiveTradingEngine(
        symbols=["QQQ"],
        dry_run=True,
        contracts=2,
        log_callback=msgs.append,
        **kwargs,
    )
    engine.trade_logger = TradeLogger(log_dir=str(tmp_path))
    return engine, msgs


def arm_long(engine, level=100.0, atr=1.0):
    asset = engine.assets["QQQ"]
    asset.current_date = datetime.date(2026, 10, 22)
    asset.state = StrategyState.ARMED_A
    asset.setup_type = SetupType.TYPE_A
    asset.direction = TradeDirection.LONG
    asset.retest_level = level
    asset.confirmation_price = level + 0.30
    asset.max_extension = level + 0.40
    asset.armed_time = datetime.datetime(2026, 10, 22, 9, 40, 0)
    return asset


def arm_short(engine, level=100.0, atr=1.0):
    asset = engine.assets["QQQ"]
    asset.current_date = datetime.date(2026, 10, 22)
    asset.state = StrategyState.ARMED_A
    asset.setup_type = SetupType.TYPE_A
    asset.direction = TradeDirection.SHORT
    asset.retest_level = level
    asset.confirmation_price = level - 0.30
    asset.min_extension = level - 0.40
    asset.armed_time = datetime.datetime(2026, 10, 22, 9, 40, 0)
    return asset


def bar(ts, o, h, l, c, v=1000.0):
    return {
        "timestamp": datetime.datetime.fromisoformat(ts),
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": v,
    }


def position(engine, long=True):
    asset = engine.assets["QQQ"]
    asset.current_date = datetime.date(2026, 10, 22)
    asset.state = StrategyState.IN_POSITION
    asset.direction = TradeDirection.LONG if long else TradeDirection.SHORT
    asset.entry_time = datetime.datetime(2026, 10, 22, 9, 45, 0)
    asset.entry_underlying_price = 100.0
    asset.entry_option_price = 2.0
    asset.contracts_initial = 2
    asset.contracts_open = 2
    asset.t1_hit = False
    asset.stop_price = 99.95 if long else 100.05
    asset.initial_stop_price = asset.stop_price
    asset.target_hod_lod = 101.0 if long else 99.0
    asset.target_t2 = 102.0 if long else 98.0
    asset.trade_id = None
    asset.contract_symbol = None
    return asset


def seed_bars(engine, bars):
    for b in bars:
        engine._append_bar("QQQ", _normalize_bar(b))


def long_setup_bars():
    """Premarket range, 5m breakout confirmation, and a touching retest."""
    return [
        # True premarket high/low: PMH 100.00 / PML 99.00.
        bar("2026-10-22T04:00:00", 99.5, 100.0, 99.0, 99.6),
        # 09:30-09:35 opening candle closes at 100.90, comfortably above PMH.
        bar("2026-10-22T09:30:00", 100.1, 100.3, 99.90, 100.2),
        bar("2026-10-22T09:31:00", 100.2, 100.4, 100.15, 100.3),
        bar("2026-10-22T09:32:00", 100.3, 100.5, 100.20, 100.4),
        bar("2026-10-22T09:33:00", 100.4, 100.7, 100.30, 100.6),
        bar("2026-10-22T09:34:00", 100.6, 101.2, 100.50, 100.9),
        # Retest: wick touches 100.00 and closes back above the level.
        bar("2026-10-22T09:35:00", 100.9, 101.0, 99.95, 100.5),
    ]


def test_retest_requires_actual_touch_and_stop_is_below_level(tmp_path):
    engine, _ = make_engine(tmp_path)
    asset = arm_long(engine)

    # Low stays above the level: no touch, no entry.
    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.3, 100.6, 100.05, 100.4),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.ARMED_A

    # Wick touches the level and closes back above: entry, stop below level.
    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:42:00", 100.3, 101.0, 99.98, 100.5),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert asset.stop_price == pytest.approx(100.0 - STOP_BUFFER)
    assert asset.initial_stop_price == pytest.approx(100.0 - STOP_BUFFER)


def test_short_stop_is_above_level_and_requires_touch(tmp_path):
    engine, _ = make_engine(tmp_path)
    asset = arm_short(engine)

    # High stays below the level: no touch.
    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 99.7, 99.95, 99.4, 99.6),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.ARMED_A

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:42:00", 99.6, 100.02, 99.0, 99.5),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert asset.stop_price == pytest.approx(100.0 + STOP_BUFFER)
    assert asset.initial_stop_price == pytest.approx(100.0 + STOP_BUFFER)


def test_t1_trims_on_bar_high_not_close(tmp_path):
    engine, _ = make_engine(tmp_path)
    asset = position(engine, long=True)

    # The high tags T1, but the close is well below it. The trim must still fire.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:50:00", 100.2, 101.05, 100.1, 100.30),
        vwap=100.0,
        ema9=100.2,
        atr=1.0,
    )

    assert asset.t1_hit is True
    assert asset.contracts_open == 1
    assert asset.banked_trim_pnl != 0.0
    assert asset.stop_price == pytest.approx(100.0)


def test_t2_trail_rides_momentum_then_exits_on_retrace(tmp_path):
    """T2 becomes a trailing take-profit when the target bar keeps closing
    beyond it. The stop locks T2 and then trails the best print until the
    first 1-minute close back through the trail."""
    engine, messages = make_engine(
        tmp_path,
        enable_t2_trail=True,
        t2_trail_atr=0.5,
    )
    asset = position(engine, long=True)
    asset.t1_hit = True
    asset.contracts_open = 1
    asset.stop_price = 100.0
    asset.target_t2 = 102.0

    # T2 tags and closes beyond: activate the trailing take-profit.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:50:00", 101.8, 102.4, 101.7, 102.3),
        vwap=100.0,
        ema9=101.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert asset.t2_trail_active is True
    # T2 is the floor; best 102.40 - 0.50 ATR = 101.90 is below it.
    assert asset.stop_price == pytest.approx(102.0)
    assert any("trailing take-profit ON" in m for m in messages)

    # A new high pulls the trail up: 103.00 - 0.50 = 102.50.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:51:00", 102.3, 103.0, 102.2, 102.9),
        vwap=100.0,
        ema9=101.5,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert asset.stop_price == pytest.approx(102.5)

    # A close back through the trail exits at the trailing take-profit.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:52:00", 102.9, 102.9, 102.2, 102.3),
        vwap=100.0,
        ema9=101.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IDLE
    assert engine.trade_log[-1]["reason"] == "T2_TRAIL_STOP"


def test_t2_trail_handles_single_contract_without_t1_trim(tmp_path):
    """One contract cannot be split at T1, but it must still trail after T2."""
    engine, messages = make_engine(tmp_path, enable_t2_trail=True)
    asset = position(engine, long=True)
    asset.contracts_open = 1
    asset.stop_price = 99.95
    asset.hard_stop_price = 0.0

    engine._manage_position(
        asset,
        bar("2026-10-22T09:50:00", 100.9, 102.5, 100.8, 102.4),
        vwap=100.0,
        ema9=101.0,
        atr=1.0,
    )
    assert any("only 1 contract open" in m for m in messages)
    assert asset.state == StrategyState.IN_POSITION
    assert asset.t1_hit is True
    assert asset.contracts_open == 1
    assert asset.t2_trail_active is True
    assert asset.stop_price >= asset.target_t2


def test_t2_trail_requires_a_close_beyond_the_target(tmp_path):
    """A wick through T2 that closes back inside still exits at T2."""
    engine, messages = make_engine(tmp_path, enable_t2_trail=True)
    asset = position(engine, long=True)
    asset.t1_hit = True
    asset.contracts_open = 1
    asset.stop_price = 100.0
    asset.target_t2 = 102.0

    engine._manage_position(
        asset,
        bar("2026-10-22T09:50:00", 101.8, 102.3, 101.5, 101.8),
        vwap=100.0,
        ema9=101.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IDLE
    assert engine.trade_log[-1]["reason"] == "T2_TARGET_HIT"


def test_t2_trail_flag_off_preserves_the_immediate_t2_exit(tmp_path):
    engine, _ = make_engine(tmp_path)
    asset = position(engine, long=True)
    asset.t1_hit = True
    asset.contracts_open = 1
    asset.stop_price = 100.0
    asset.target_t2 = 102.0

    engine._manage_position(
        asset,
        bar("2026-10-22T09:50:00", 101.8, 102.5, 101.7, 102.4),
        vwap=100.0,
        ema9=101.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IDLE
    assert engine.trade_log[-1]["reason"] == "T2_TARGET_HIT"


def test_t2_trail_works_on_the_short_side(tmp_path):
    engine, _ = make_engine(
        tmp_path,
        enable_t2_trail=True,
        t2_trail_atr=0.5,
    )
    asset = position(engine, long=False)
    asset.t1_hit = True
    asset.contracts_open = 1
    asset.stop_price = 100.0
    asset.target_t2 = 98.0

    # T2 tags and closes below: activate; T2 is the profit floor.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:50:00", 98.2, 98.3, 97.7, 97.8),
        vwap=100.0,
        ema9=99.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert asset.t2_trail_active is True
    assert asset.stop_price == pytest.approx(98.0)

    # A new low pulls the trail down: 97.00 + 0.50 = 97.50.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:51:00", 97.8, 97.9, 97.0, 97.1),
        vwap=100.0,
        ema9=98.5,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert asset.stop_price == pytest.approx(97.5)

    engine._manage_position(
        asset,
        bar("2026-10-22T09:52:00", 97.1, 97.8, 97.0, 97.6),
        vwap=100.0,
        ema9=98.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IDLE
    assert engine.trade_log[-1]["reason"] == "T2_TRAIL_STOP"


def test_wick_through_stop_holds_but_five_min_close_exits(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = position(engine, long=True)

    # 09:45-09:49: one wick below the stop, but every close holds above it.
    seed_bars(engine, [
        bar("2026-10-22T09:45:00", 100.0, 100.10, 99.90, 100.05),
        bar("2026-10-22T09:46:00", 100.05, 100.10, 99.92, 100.04),
        bar("2026-10-22T09:47:00", 100.04, 100.10, 99.93, 100.06),
        bar("2026-10-22T09:48:00", 100.06, 100.10, 99.94, 100.05),
        bar("2026-10-22T09:49:00", 100.05, 100.10, 99.90, 100.05),
    ])
    engine._manage_position(
        asset,
        bar("2026-10-22T09:49:00", 100.05, 100.10, 99.90, 100.05),
        vwap=100.0,
        ema9=100.0,
        atr=0.5,
    )
    assert asset.state == StrategyState.IN_POSITION
    assert any("STOP HELD" in m for m in messages)

    # 09:50-09:54: the completed 5-minute candle closes through the stop.
    seed_bars(engine, [
        bar("2026-10-22T09:50:00", 100.00, 100.00, 99.80, 99.90),
        bar("2026-10-22T09:51:00", 99.90, 99.92, 99.78, 99.88),
        bar("2026-10-22T09:52:00", 99.88, 99.90, 99.76, 99.86),
        bar("2026-10-22T09:53:00", 99.86, 99.88, 99.75, 99.85),
        bar("2026-10-22T09:54:00", 99.85, 99.87, 99.74, 99.84),
    ])
    engine._manage_position(
        asset,
        bar("2026-10-22T09:54:00", 99.85, 99.87, 99.74, 99.84),
        vwap=100.0,
        ema9=99.9,
        atr=0.5,
    )
    assert asset.state == StrategyState.IDLE
    assert any("STOP_LOSS" in m for m in messages)


def test_intrabar_blowthrough_exits_even_when_close_recovers(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = position(engine, long=True)

    seed_bars(engine, [
        bar("2026-10-22T09:45:00", 100.0, 100.10, 99.90, 100.05),
        bar("2026-10-22T09:46:00", 100.05, 100.10, 99.92, 100.04),
        bar("2026-10-22T09:47:00", 100.04, 100.10, 99.93, 100.06),
        bar("2026-10-22T09:48:00", 100.06, 100.10, 99.94, 100.05),
    ])
    # 0.5 x ATR below 99.95 is 99.70; this wick is far deeper, so the backup
    # invalidation must fire even though the close is back at 100.05.
    engine._manage_position(
        asset,
        bar("2026-10-22T09:49:00", 100.05, 100.10, 99.40, 100.05),
        vwap=100.0,
        ema9=100.0,
        atr=0.5,
    )
    assert asset.state == StrategyState.IDLE
    assert any("BLOWTHROUGH_STOP" in m for m in messages)


def test_loss_lockout_uses_total_pnl_not_just_runner(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = position(engine, long=True)
    asset.banked_trim_pnl = 200.0
    asset.contracts_open = 1

    # Runner loses $8, but the trade banked $200 at T1. A trailing-stop exit is
    # a winner and must not trigger the loss lockout.
    engine._exit_trade(asset, exit_price=99.90, reason="TRAIL_STOP")
    assert engine.had_loss_today is False

    # A stop-out with the same total is a failed setup and does lock the day.
    engine2, _ = make_engine(tmp_path / "two")
    asset2 = position(engine2, long=True)
    asset2.banked_trim_pnl = 200.0
    asset2.contracts_open = 1
    engine2._exit_trade(asset2, exit_price=99.90, reason="STOP_LOSS")
    assert engine2.had_loss_today is True


def test_indicators_and_five_minute_bars_are_session_isolated(tmp_path):
    engine, _ = make_engine(tmp_path)

    # Prior session with wildly different prices.
    engine._append_bar(
        "QQQ",
        _normalize_bar(bar("2026-10-21T10:00:00", 50.0, 60.0, 40.0, 55.0)),
    )
    # Current session.
    for i in range(6):
        engine._append_bar(
            "QQQ",
            _normalize_bar(
                bar(
                    f"2026-10-22T09:3{i}:00",
                    100.0,
                    100.4,
                    99.8,
                    100.2,
                )
            ),
        )

    session = engine._session_bars("QQQ", pd.Timestamp("2026-10-22 09:36:00"))
    assert len(session) == 6
    assert all(ts.date() == datetime.date(2026, 10, 22) for ts in session.index)

    vwap, ema9, atr = engine._compute_indicators(session)
    assert 99.8 <= vwap <= 100.4
    assert 99.8 <= ema9 <= 100.4
    assert atr > 0


def test_trade_logger_marks_stopped_out_trade_as_setup_failed(tmp_path):
    logger = TradeLogger(log_dir=str(tmp_path))
    entry_time = datetime.datetime(2026, 10, 22, 9, 45, 0)
    trade_id = logger.start_trade(
        symbol="QQQ",
        direction="LONG",
        contract_symbol="QQQ261022C00500000",
        contract_type="CALL",
        setup_type="TYPE_A",
        entry_time=entry_time,
        entry_underlying_price=100.0,
        entry_option_price=2.0,
        initial_contracts=2,
        entry_reason="test",
        retest_level=99.95,
        stop_price=99.95,
        target_t1=101.0,
        target_t2=102.0,
        initial_stop_price=99.90,
    )

    # Net positive because of a trim, but the runner was stopped out.
    logger.record_trim(
        trade_id=trade_id,
        trim_time=entry_time + datetime.timedelta(minutes=10),
        trim_underlying_price=101.0,
        trim_option_price=3.0,
        trim_qty=1,
        trim_reason="T1",
        banked_trim_pnl=100.0,
    )
    logger.close_trade(
        trade_id=trade_id,
        exit_time=entry_time + datetime.timedelta(minutes=15),
        exit_underlying_price=99.9,
        exit_option_price=1.9,
        exit_reason="STOP_LOSS",
        detailed_exit_reason="5m close through stop",
        runner_pnl=-10.0,
        remaining_qty=1,
    )

    trade = logger.trades[trade_id]
    assert trade.result == "WIN"
    assert trade.setup_failed is True
    assert trade.initial_stop_price == 99.90
    assert trade.r_multiple != 0.0


def test_end_to_end_confirmation_retest_entry_t1_and_trail(tmp_path):
    """Drive completed 1-minute bars through the whole state machine.

    This is the regression guard for the live path itself: 5-minute close
    confirmation, wick retest entry, T1 trim on the bar extreme, and the runner
    exit. Unit tests cover the individual rules; this covers their wiring.
    """
    engine, messages = make_engine(tmp_path)

    bars = long_setup_bars() + [
        # T1 (session HOD 101.20) is tagged intrabar; close is lower.
        bar("2026-10-22T09:36:00", 100.5, 101.25, 100.40, 101.0),
        # Runner closes below the breakeven stop -> trail exit.
        bar("2026-10-22T09:37:00", 101.0, 101.1, 100.35, 100.4),
    ]
    for b in bars:
        engine.on_new_bar("QQQ", b)

    asset = engine.assets["QQQ"]
    assert any("ARMED LONG" in m for m in messages)
    assert any("ENTRY TRIGGERED" in m for m in messages)
    assert any("T1 HIT" in m for m in messages)
    assert any("TRAIL_STOP" in m for m in messages)
    assert asset.state == StrategyState.IDLE
    assert asset.daily_trade_count == 1

    trades = list(engine.trade_logger.trades.values())
    assert len(trades) == 1
    trade = trades[0]
    assert trade.direction == "LONG"
    assert trade.retest_level == pytest.approx(100.0)
    assert trade.initial_stop_price == pytest.approx(99.95)
    assert trade.target_t1 == pytest.approx(101.20)
    assert trade.trimmed is True
    assert trade.trim_underlying_price == pytest.approx(101.20)
    assert trade.exit_reason == "TRAIL_STOP"
    assert trade.result == "WIN"
    assert trade.setup_failed is False


def test_end_to_end_five_minute_close_stop_locks_out_the_day(tmp_path):
    """A 5m close through the initial stop must exit and lock the day.

    Wicks through the stop do not exit. The completed candle that closes below
    the stop does, and the resulting stop-out must set the daily loss lockout.
    """
    engine, messages = make_engine(tmp_path)

    bars = long_setup_bars() + [
        # Wicks pierce the 99.95 stop, but every close holds above it.
        bar("2026-10-22T09:36:00", 100.5, 100.6, 99.90, 100.4),
        bar("2026-10-22T09:37:00", 100.4, 100.5, 99.92, 100.3),
        bar("2026-10-22T09:38:00", 100.3, 100.4, 99.91, 100.2),
        # 09:35-09:40 candle closes at 99.90, through the stop.
        bar("2026-10-22T09:39:00", 100.2, 100.3, 99.80, 99.90),
    ]
    for b in bars:
        engine.on_new_bar("QQQ", b)

    asset = engine.assets["QQQ"]
    assert any("STOP_LOSS" in m for m in messages)
    assert asset.state == StrategyState.IDLE
    assert engine.had_loss_today is True

    trade = list(engine.trade_logger.trades.values())[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.result == "LOSS"
    assert trade.setup_failed is True
    assert trade.initial_stop_price == pytest.approx(99.95)


def test_cramped_target_logs_once_and_blocks_entry(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = arm_long(engine, level=100.0)
    # The setup made a shallow push (max extension 100.50) and the retest
    # closes at 100.30: only $0.20 of room versus the $0.50 required.
    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.4, 100.5, 99.98, 100.3),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.ARMED_A
    assert sum("WAITING for room" in m for m in messages) == 1

    # A second cramped bar must not spam the log for the same setup.
    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:42:00", 100.3, 100.45, 99.97, 100.25),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.ARMED_A
    assert sum("WAITING for room" in m for m in messages) == 1



def test_gap_gate_allows_normal_daily_gaps_and_blocks_extreme(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = engine.assets["QQQ"]
    asset.pmh, asset.pml = 101.0, 100.0
    asset.prior_close = 100.0

    # A 1.5% open gap is normal and must no longer skip the whole day.
    engine._evaluate_open_gates(
        asset, bar("2026-10-30T09:30:00", 101.5, 101.6, 101.4, 101.5)
    )
    assert asset.daily_gated is False

    # The guard remains for genuine news gaps above 3%.
    engine._evaluate_open_gates(
        asset, bar("2026-10-30T09:31:00", 103.1, 103.2, 103.0, 103.1)
    )
    assert asset.daily_gated is True
    assert any("3.0%" in message for message in messages)


# --- Profitability package regressions ---


def test_risk_based_sizing_and_hard_stop(tmp_path):
    """R is a real dollar risk unit; sizing and the hard stop must use it."""
    messages = []
    engine = LiveTradingEngine(
        symbols=["QQQ"],
        dry_run=True,
        risk_budget=200.0,
        max_contracts=5,
        min_t1_r=1.5,
        entry_start_time=datetime.time(9, 35),
        log_callback=messages.append,
    )
    engine.trade_logger = TradeLogger(log_dir=str(tmp_path))

    asset = arm_long(engine, level=100.0)
    asset.max_extension = 101.1
    asset.pmh, asset.pml = 100.0, 99.0

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.0, 101.0, 99.98, 100.15),
        vwap=100.0,
        atr=1.0,
    )

    assert asset.state == StrategyState.IN_POSITION
    # R = max(0.5*ATR, |fill - thesis stop| + 0.25, 0.20)
    #   = max(0.50, 0.20 + 0.25, 0.20) = 0.50
    assert asset.initial_risk_points == pytest.approx(0.50)
    assert asset.hard_stop_price == pytest.approx(99.65)
    # qty = floor(200 / (0.50 * 100 * 0.80)) = 5
    assert asset.contracts_open == 5
    assert asset.planned_risk_dollars == pytest.approx(200.0)

    trade = engine.trade_logger.trades[asset.trade_id]
    assert trade.initial_risk_points == pytest.approx(0.50)
    assert trade.hard_stop_price == pytest.approx(99.65)
    assert trade.planned_risk_dollars == pytest.approx(200.0)


def test_skinny_retest_close_is_rejected(tmp_path):
    """A 3-cent close beyond the level is noise, not a rejection."""
    engine, messages = make_engine(tmp_path)
    asset = arm_long(engine, level=100.0)
    asset.max_extension = 100.9

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.0, 100.2, 99.98, 100.03),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.ARMED_A
    assert any("WEAK RETEST" in m for m in messages)

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:42:00", 100.05, 100.35, 99.98, 100.25),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION


def test_rejection_candle_quality_filter(tmp_path):
    """The retest close must be in the upper/lower third when enabled."""
    engine, messages = make_engine(tmp_path)
    engine.require_rejection_candle = True
    asset = arm_long(engine, level=100.0)
    asset.max_extension = 100.9

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.2, 100.4, 99.95, 100.12),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.ARMED_A
    assert any("WEAK RETEST" in m for m in messages)

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:42:00", 100.2, 100.4, 99.95, 100.35),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION


def test_moderate_extension_still_allows_retest(tmp_path):
    """A breakout that ran ~1.4 ATR may still retest and enter.

    The 60-minute expiry and the 0.5-ATR no-chase entry check remain in force;
    this only stops a healthy retest from being discarded solely because the
    initial 5-minute breakout candle had already moved 1.2-1.5 ATR.
    """
    assert MAX_EXTENSION_ATR >= 1.5
    engine, messages = make_engine(tmp_path)
    asset = arm_long(engine, level=100.0)
    asset.max_extension = 101.3
    asset.pmh, asset.pml = 101.4, 99.0

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.2, 101.4, 99.99, 100.5),
        vwap=100.0,
        atr=1.0,
    )

    assert asset.state == StrategyState.IN_POSITION
    assert not any("Setup expired: price extended" in m for m in messages)


def test_already_extended_confirmation_can_wait_for_retest(tmp_path):
    """A breakout already extended at confirmation can still wait for a retest.

    The extension clock must start at the confirmation close. Otherwise a 5m
    candle that closes several ATR beyond the level arms and expires on the very
    next bar, which is what produced 80 extension expiries and zero entries.
    """
    engine, messages = make_engine(tmp_path)
    asset = arm_long(engine, level=100.0)
    asset.confirmation_price = 103.0
    asset.max_extension = 103.2
    asset.pmh, asset.pml = 103.3, 99.0

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.2, 103.3, 99.99, 100.5),
        vwap=100.0,
        atr=1.0,
    )

    assert asset.state == StrategyState.IN_POSITION
    assert not any("Setup expired: price extended" in m for m in messages)


def _volume_bars(last_bucket_volume: float):
    bars = []
    start = datetime.datetime(2026, 10, 22, 9, 30)
    for i in range(30):
        ts = start + datetime.timedelta(minutes=i)
        vol = last_bucket_volume if i >= 25 else 5000.0
        bars.append(bar(ts.isoformat(), 100.0, 100.1, 99.9, 100.0, v=vol))
    return bars


def test_relative_volume_filter_blocks_low_volume_confirmation(tmp_path):
    low_engine, low_msgs = make_engine(tmp_path)
    seed_bars(low_engine, _volume_bars(5000.0))
    low_asset = low_engine.assets["QQQ"]
    low_asset.current_date = datetime.date(2026, 10, 22)
    low_asset.pmh, low_asset.pml = 99.0, 98.0
    low_engine.min_relative_volume = 2.0

    bar5 = {
        "timestamp": pd.Timestamp("2026-10-22 09:59:00"),
        "open": 100.0,
        "high": 100.1,
        "low": 99.9,
        "close": 100.0,
        "volume": 5000.0,
    }
    low_engine._check_confirmation(
        low_asset,
        bar5,
        vwap=99.0,
        ema9=99.0,
        atr=1.0,
        bar_time=pd.Timestamp("2026-10-22 09:59:00"),
    )
    assert low_asset.state == StrategyState.IDLE
    assert any("CONFIRMATION SKIPPED" in m for m in low_msgs)

    high_engine, _ = make_engine(tmp_path)
    seed_bars(high_engine, _volume_bars(15000.0))
    high_asset = high_engine.assets["QQQ"]
    high_asset.current_date = datetime.date(2026, 10, 22)
    high_asset.pmh, high_asset.pml = 99.0, 98.0
    high_engine.min_relative_volume = 2.0

    high_engine._check_confirmation(
        high_asset,
        bar5,
        vwap=99.0,
        ema9=99.0,
        atr=1.0,
        bar_time=pd.Timestamp("2026-10-22 09:59:00"),
    )
    assert high_asset.state in (StrategyState.ARMED_A, StrategyState.ARMED_B)


def test_relative_volume_baseline_excludes_opening_spike(tmp_path):
    """A normal post-open bar must not look quiet just because 09:30 was huge."""
    engine, _ = make_engine(tmp_path)
    bars = []
    start = datetime.datetime(2026, 10, 22, 9, 30)
    for i in range(50):  # 09:30-10:19, ten completed 5m buckets
        ts = start + datetime.timedelta(minutes=i)
        per_minute = 10000.0 if i < 30 else 2000.0
        bars.append(bar(ts.isoformat(), 100.0, 100.1, 99.9, 100.0, v=per_minute))
    seed_bars(engine, bars)

    rel_vol = engine._relative_volume("QQQ", pd.Timestamp("2026-10-22 10:19"))
    assert rel_vol is not None
    assert rel_vol == pytest.approx(1.0, abs=0.05)


def test_hard_stop_caps_loss_before_t1(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = position(engine, long=True)
    asset.hard_stop_price = 99.70
    asset.initial_risk_points = 0.30
    asset.planned_risk_dollars = 48.0

    engine._manage_position(
        asset,
        bar("2026-10-22T09:46:00", 100.0, 100.1, 99.65, 99.80),
        vwap=100.0,
        ema9=100.0,
        atr=1.0,
    )

    assert asset.state == StrategyState.IDLE
    assert any("HARD_STOP" in m for m in messages)


def test_planned_risk_drives_r_multiple(tmp_path):
    """A hard-stop loss must be about -1R, not the old fictional -18R."""
    engine = LiveTradingEngine(
        symbols=["QQQ"],
        dry_run=True,
        risk_budget=200.0,
        max_contracts=5,
        min_t1_r=1.5,
        entry_start_time=datetime.time(9, 35),
        log_callback=lambda m: None,
    )
    engine.trade_logger = TradeLogger(log_dir=str(tmp_path))

    asset = arm_long(engine, level=100.0)
    asset.max_extension = 101.1
    asset.pmh, asset.pml = 100.0, 99.0
    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.0, 101.0, 99.98, 100.15),
        vwap=100.0,
        atr=1.0,
    )
    assert asset.state == StrategyState.IN_POSITION
    trade_id = asset.trade_id

    engine._exit_trade(
        asset,
        exit_price=99.65,
        reason="HARD_STOP",
        bar_time=datetime.datetime(2026, 10, 22, 9, 46, 0),
    )

    trade = engine.trade_logger.trades[trade_id]
    assert trade.planned_risk_dollars == pytest.approx(200.0)
    assert trade.exit_reason == "HARD_STOP"
    assert trade.setup_failed is True
    assert trade.r_multiple == pytest.approx(-1.0, abs=0.02)


def test_atr_seed_replaces_opening_range(tmp_path):
    engine, _ = make_engine(tmp_path)
    prior = []
    start = datetime.datetime(2026, 10, 21, 9, 30)
    for i in range(30):
        ts = start + datetime.timedelta(minutes=i)
        prior.append(bar(ts.isoformat(), 100.0, 100.25, 99.75, 100.0))
    engine.seed_atr("QQQ", prior)

    session = pd.DataFrame(
        [
            {"open": 100.0, "high": 101.5, "low": 98.5, "close": 100.0, "volume": 1000.0}
            for _ in range(5)
        ],
        index=pd.date_range("2026-10-22 09:30", periods=5, freq="1min"),
    )
    atr = engine._compute_indicators(session, symbol="QQQ")[2]
    assert 0.4 < atr < 1.5

    fresh, _ = make_engine(tmp_path)
    raw_atr = fresh._compute_indicators(session, symbol="QQQ")[2]
    assert raw_atr > 2.5


def test_atr_seed_refreshes_from_prior_session_at_daily_reset(tmp_path):
    engine, _ = make_engine(tmp_path)
    asset = engine.assets["QQQ"]
    asset.current_date = datetime.date(2026, 10, 30)

    # A stale seed captured when the daemon started days ago.
    engine.atr_history["QQQ"] = [0.01] * 14

    # Three completed 5-minute bars from the prior session, each $1.00 wide.
    start = pd.Timestamp("2026-10-30 09:30:00")
    for i in range(15):
        ts = start + pd.Timedelta(minutes=i)
        engine._append_bar(
            "QQQ",
            {
                "timestamp": ts,
                "open": 100.0,
                "high": 101.0,
                "low": 100.0,
                "close": 100.5,
                "volume": 1000.0,
            },
        )

    engine._start_new_day(asset, pd.Timestamp("2026-11-02 04:00:00"))

    assert engine.atr_history["QQQ"] == pytest.approx([1.0, 1.0, 1.0])


def test_entry_window_start_blocks_early_entries(tmp_path):
    early, _ = make_engine(tmp_path)
    early.entry_start_time = datetime.time(9, 45)
    for b in long_setup_bars():
        early.on_new_bar("QQQ", b)
    assert early.assets["QQQ"].state == StrategyState.IDLE

    late, _ = make_engine(tmp_path)
    late.entry_start_time = datetime.time(9, 35)
    for b in long_setup_bars():
        late.on_new_bar("QQQ", b)
    assert late.assets["QQQ"].state in (
        StrategyState.ARMED_A,
        StrategyState.ARMED_B,
        StrategyState.IN_POSITION,
    )


def _near_setup_bars():
    bars = []
    for minute in range(15):
        ts = f"2026-10-22T09:{30 + minute:02d}:00"
        close = 101.0 + minute * 0.15
        bars.append(bar(ts, close - 0.1, close + 0.2, close - 0.2, close))
    return bars


def test_near_retest_uses_support_between_pm_level_and_close(tmp_path):
    engine, _ = make_engine(tmp_path)
    engine.enable_near_retest = True
    engine.near_retest_trigger_atr = 1.0
    asset = engine.assets["QQQ"]
    asset.pmh, asset.pml = 100.0, 99.0
    seed_bars(engine, _near_setup_bars())

    engine._check_confirmation(
        asset,
        {
            "timestamp": pd.Timestamp("2026-10-22 09:40:00"),
            "open": 102.0,
            "high": 103.2,
            "low": 101.8,
            "close": 103.0,
            "volume": 1000.0,
        },
        vwap=102.0,
        ema9=102.5,
        atr=1.0,
        bar_time=pd.Timestamp("2026-10-22 09:45:00"),
    )

    assert asset.state in (StrategyState.ARMED_A, StrategyState.ARMED_B)
    assert asset.retest_level > asset.pmh
    assert asset.retest_level < 103.0
    assert asset.retest_level_source != "PM"


def test_near_retest_is_off_by_default(tmp_path):
    engine, _ = make_engine(tmp_path)
    asset = engine.assets["QQQ"]
    asset.pmh, asset.pml = 100.0, 99.0
    seed_bars(engine, _near_setup_bars())

    engine._check_confirmation(
        asset,
        {
            "timestamp": pd.Timestamp("2026-10-22 09:40:00"),
            "open": 102.0,
            "high": 103.2,
            "low": 101.8,
            "close": 103.0,
            "volume": 1000.0,
        },
        vwap=102.0,
        ema9=102.5,
        atr=1.0,
        bar_time=pd.Timestamp("2026-10-22 09:45:00"),
    )

    assert asset.retest_level == pytest.approx(100.0)
    assert asset.retest_level_source == "PM"


def continuation_setup_bars():
    """Premarket range, a 5m breakout signal, then a 5m continuation close."""
    return [
        # PMH 100.00 / PML 98.00 -> pm_range 2.00.
        bar("2026-10-22T04:00:00", 99.0, 100.0, 98.0, 99.0),
        # Confirmation 5m candle: high 101.20, low 100.00, close 100.90.
        bar("2026-10-22T09:30:00", 100.1, 100.3, 100.0, 100.2),
        bar("2026-10-22T09:31:00", 100.2, 100.5, 100.1, 100.4),
        bar("2026-10-22T09:32:00", 100.4, 100.8, 100.3, 100.6),
        bar("2026-10-22T09:33:00", 100.6, 101.0, 100.5, 100.8),
        bar("2026-10-22T09:34:00", 100.8, 101.2, 100.6, 100.9),
        # Next 5m candle holds above the signal high; low 100.80 does not
        # retest the 100.00 level. Close 101.50 is the continuation entry.
        bar("2026-10-22T09:35:00", 100.9, 101.3, 100.8, 101.1),
        bar("2026-10-22T09:36:00", 101.1, 101.4, 101.0, 101.2),
        bar("2026-10-22T09:37:00", 101.2, 101.6, 101.1, 101.4),
        bar("2026-10-22T09:38:00", 101.4, 101.7, 101.3, 101.6),
        bar("2026-10-22T09:39:00", 101.6, 101.8, 101.5, 101.5),
    ]


def test_continuation_entry_after_5m_close_above_signal_high(tmp_path):
    engine, messages = make_engine(tmp_path)
    engine.enable_continuation = True
    engine.entry_start_time = datetime.time(9, 35)
    engine.min_t1_r = 1.5

    for i, b in enumerate(continuation_setup_bars()):
        engine.on_new_bar("QQQ", b)
        if i == 0:
            # Give the replay a stable ATR(14) seed for the target math.
            engine.atr_history["QQQ"] = [1.0] * 14

    asset = engine.assets["QQQ"]
    assert asset.state == StrategyState.IN_POSITION
    assert asset.setup_type == SetupType.TYPE_C
    assert asset.entry_underlying_price == pytest.approx(101.5)
    assert asset.stop_price < asset.entry_underlying_price
    assert asset.target_hod_lod > 101.8  # T1 extends beyond the session HOD
    assert asset.target_t2 > asset.target_hod_lod
    assert any("CONTINUATION LONG" in m for m in messages)
    assert any("ENTRY TRIGGERED" in m for m in messages)

    trade = list(engine.trade_logger.trades.values())[0]
    assert trade.setup_type == "TYPE_C"
    assert trade.retest_level == pytest.approx(100.0)  # confirmation low
    assert trade.initial_stop_price == pytest.approx(
        trade.entry_underlying_price - 1.0, abs=0.05
    )
    assert trade.initial_risk_points == pytest.approx(
        abs(trade.entry_underlying_price - trade.initial_stop_price) + 0.25,
        abs=0.02,
    )
    assert trade.target_t1 >= (
        trade.entry_underlying_price + 1.5 * trade.initial_risk_points - 0.01
    )


def test_continuation_skips_when_close_is_too_far_beyond_signal(tmp_path):
    engine, messages = make_engine(tmp_path)
    engine.enable_continuation = True
    engine.entry_start_time = datetime.time(9, 35)

    bars = continuation_setup_bars()[:-5]  # through the 09:34 signal candle
    bars += [
        # The next 5m close is 1.8 ATR beyond the signal high: chasing.
        bar("2026-10-22T09:35:00", 101.8, 102.2, 101.7, 102.0),
        bar("2026-10-22T09:36:00", 102.0, 102.6, 101.9, 102.4),
        bar("2026-10-22T09:37:00", 102.4, 102.8, 102.3, 102.6),
        bar("2026-10-22T09:38:00", 102.6, 103.0, 102.5, 102.9),
        bar("2026-10-22T09:39:00", 102.9, 103.2, 102.8, 103.0),
    ]
    for i, b in enumerate(bars):
        engine.on_new_bar("QQQ", b)
        if i == 0:
            engine.atr_history["QQQ"] = [1.0] * 14

    asset = engine.assets["QQQ"]
    assert asset.daily_trade_count == 0
    assert asset.state != StrategyState.IN_POSITION
    assert any("CONTINUATION SKIPPED" in m and "no chasing" in m for m in messages), "\n".join(messages)


def test_continuation_is_off_by_default(tmp_path):
    engine, _ = make_engine(tmp_path)
    engine.entry_start_time = datetime.time(9, 35)
    for i, b in enumerate(continuation_setup_bars()):
        engine.on_new_bar("QQQ", b)
        if i == 0:
            engine.atr_history["QQQ"] = [1.0] * 14

    asset = engine.assets["QQQ"]
    assert asset.state in (StrategyState.ARMED_A, StrategyState.ARMED_B)
    assert asset.daily_trade_count == 0


def test_deep_retest_penetration_voids_setup(tmp_path):
    """A wick far through the level means the level failed, not a retest."""
    engine, messages = make_engine(tmp_path)
    asset = arm_long(engine, level=100.0)

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.2, 100.6, 99.50, 99.80),
        vwap=100.0,
        atr=1.0,
    )

    assert asset.state == StrategyState.IDLE
    assert any("RETEST FAILED: penetration" in m for m in messages)


def test_index_trend_logs_only_after_a_valid_retest(tmp_path):
    """A bearish index must not be reported as skipping a non-touch bar."""
    engine, messages = make_engine(tmp_path)
    engine.require_index_trend = True
    engine._index_trend = lambda _dt: -1
    asset = arm_long(engine, level=100.0)
    asset.max_extension = 101.5
    asset.pmh, asset.pml = 101.5, 99.0

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.2, 101.5, 100.05, 100.40),
        vwap=100.0,
        atr=1.0,
    )

    assert asset.state == StrategyState.ARMED_A
    assert not any("ENTRY SKIPPED" in m for m in messages)


def test_armed_setup_clears_after_entry_window_closes(tmp_path):
    """An ARMED state must not linger in the monitor after 11:00 ET."""
    engine, messages = make_engine(tmp_path)
    for b in long_setup_bars()[:6]:
        engine.on_new_bar("QQQ", b)
    assert engine.assets["QQQ"].state == StrategyState.ARMED_A

    engine.on_new_bar(
        "QQQ", bar("2026-10-22T11:00:00", 100.5, 100.6, 100.4, 100.5)
    )

    assert engine.assets["QQQ"].state == StrategyState.IDLE
    assert any("entry-window close" in m for m in messages)


def test_index_trend_filter_blocks_countertrend_long(tmp_path):
    messages = []
    engine = LiveTradingEngine(
        symbols=["QQQ", "MSFT"],
        dry_run=True,
        require_index_trend=True,
        log_callback=messages.append,
    )
    engine.trade_logger = TradeLogger(log_dir=str(tmp_path))

    start = datetime.datetime(2026, 10, 22, 9, 30)
    for i in range(10):
        price = 100.0 - i * 0.1
        engine._append_bar(
            "QQQ",
            _normalize_bar(
                bar(
                    (start + datetime.timedelta(minutes=i)).isoformat(),
                    price,
                    price + 0.05,
                    price - 0.15,
                    price - 0.05,
                )
            ),
        )
    engine.assets["QQQ"].current_date = datetime.date(2026, 10, 22)

    msft = engine.assets["MSFT"]
    msft.current_date = datetime.date(2026, 10, 22)
    msft.pmh, msft.pml = 100.0, 99.0
    msft.state = StrategyState.IDLE

    engine._check_confirmation(
        msft,
        {
            "timestamp": pd.Timestamp("2026-10-22 09:39:00"),
            "open": 100.5,
            "high": 101.1,
            "low": 100.4,
            "close": 101.0,
            "volume": 1000.0,
        },
        vwap=100.0,
        ema9=100.0,
        atr=1.0,
        bar_time=pd.Timestamp("2026-10-22 09:39:00"),
    )

    assert msft.state == StrategyState.IDLE
    assert any("QQQ/SPY trend is bearish" in m for m in messages)


class _FakeTradingClient:
    def __init__(self):
        self.requests = []
        self.last_qty = 0

    def get_account(self):
        return SimpleNamespace(options_buying_power="10000", cash="10000")

    def submit_order(self, req):
        self.requests.append(req)
        self.last_qty = int(req.qty)
        return SimpleNamespace(id="order-1", status="accepted")

    def get_order_by_id(self, order_id):
        return SimpleNamespace(
            id=order_id,
            status="filled",
            filled_avg_price="1.05",
            filled_qty=str(self.last_qty),
            filled_at=None,
        )

    def cancel_order_by_id(self, order_id):
        return None


class _FakeOptionDataClient:
    def get_option_latest_quote(self, req):
        symbols = req.symbol_or_symbols
        if isinstance(symbols, str):
            symbols = [symbols]
        return {
            s: SimpleNamespace(
                bid_price=1.00, ask_price=1.10, bid_size=20, ask_size=20
            )
            for s in symbols
        }


def test_executor_uses_limit_orders_at_the_quote():
    executor = AlpacaOptionsExecutor.__new__(AlpacaOptionsExecutor)
    executor.paper = True
    executor.trading_client = _FakeTradingClient()
    executor.option_data_client = _FakeOptionDataClient()
    executor.max_option_spread = 0.25
    executor.max_option_spread_pct = 0.03
    executor.min_option_open_interest = 100

    buy = executor.buy_to_open("QQQ_C_SIM", qty=2)
    assert buy["success"] is True
    assert buy["filled_qty"] == 2
    assert buy["order_type"] == "LIMIT"
    assert buy["limit_price"] == pytest.approx(1.10)
    first_req = executor.trading_client.requests[0]
    assert getattr(first_req, "limit_price", None) == pytest.approx(1.10)

    sell = executor.sell_to_close("QQQ_C_SIM", qty=1, reason="T1")
    assert sell["success"] is True
    assert sell["order_type"] == "LIMIT"
    assert sell["limit_price"] == pytest.approx(1.00)


def test_oversized_risk_unit_skips_entry(tmp_path):
    """If one contract would exceed the risk budget, do not take the trade."""
    messages = []
    engine = LiveTradingEngine(
        symbols=["QQQ"],
        dry_run=True,
        risk_budget=50.0,
        max_contracts=3,
        min_t1_r=1.5,
        entry_start_time=datetime.time(9, 35),
        log_callback=messages.append,
    )
    engine.trade_logger = TradeLogger(log_dir=str(tmp_path))

    asset = arm_long(engine, level=100.0)
    asset.max_extension = 101.8
    asset.pmh, asset.pml = 100.0, 99.0

    engine._check_retest_and_entry(
        asset,
        bar("2026-10-22T09:41:00", 100.05, 100.4, 99.98, 100.25),
        vwap=100.0,
        atr=2.0,
    )

    assert asset.state == StrategyState.IDLE
    assert asset.trade_id is None
    assert any("NO SIZE" in m for m in messages)


# ─── Profitability-review fixes (Nov 26) ───


def test_t2_is_never_inside_t1_when_t1_exceeds_t2_band(tmp_path):
    """A far T1 (beyond the 2-3R T2 clamp) used to leave T2 inside T1."""
    engine, _ = make_engine(tmp_path, t2_min_r=2.0, t2_max_r=3.0)
    asset = arm_long(engine, level=100.0)
    asset.pmh, asset.pml = 100.0, 99.0
    asset.max_extension = 106.0  # session HOD far above: T1 ~ 5R
    ok = engine._execute_entry(
        asset, fill_price=100.5, level=100.0,
        bar_time=datetime.datetime(2026, 10, 22, 9, 50), atr=1.0,
    )
    assert ok
    assert asset.target_hod_lod == pytest.approx(106.0)
    assert asset.target_t2 > asset.target_hod_lod


def test_t2_is_never_inside_t1_short(tmp_path):
    engine, _ = make_engine(tmp_path, t2_min_r=2.0, t2_max_r=3.0)
    asset = arm_short(engine, level=100.0)
    asset.pmh, asset.pml = 101.0, 100.0
    asset.min_extension = 94.0
    ok = engine._execute_entry(
        asset, fill_price=99.5, level=100.0,
        bar_time=datetime.datetime(2026, 10, 22, 9, 50), atr=1.0,
    )
    assert ok
    assert asset.target_t2 < asset.target_hod_lod


def test_deep_wick_after_t1_is_trail_not_blowthrough(tmp_path):
    """After T1 the runner exits on the trail; a profitable deep wick must not
    be labelled BLOWTHROUGH_STOP or trigger the failed-setup lockout."""
    engine, messages = make_engine(tmp_path)
    asset = position(engine, long=True)
    asset.t1_hit = True
    asset.contracts_open = 1
    asset.stop_price = 101.50  # trailed well above entry
    asset.target_t2 = 105.0
    engine.atr_history["QQQ"] = [1.0] * 14
    seed_bars(engine, [
        bar(f"2026-10-22T09:{m:02d}:00", 101.9, 102.0, 101.8, 101.9) for m in range(30, 50)
    ])
    # Wick 0.9 below the stop, close back above it: hold.
    engine._manage_position(
        asset, bar("2026-10-22T09:50:00", 101.9, 102.0, 100.6, 101.7), 101.0, 101.5, 1.0
    )
    assert asset.state == StrategyState.IN_POSITION
    # 1-minute close through the trail: TRAIL_STOP, no lockout.
    engine._manage_position(
        asset, bar("2026-10-22T09:51:00", 101.7, 101.7, 101.2, 101.3), 101.0, 101.5, 1.0
    )
    assert asset.state == StrategyState.IDLE
    assert not any("BLOWTHROUGH_STOP" in m for m in messages)
    assert any("TRADE CLOSED (TRAIL_STOP)" in m for m in messages)
    assert engine.had_loss_today is False


def test_short_extension_expiry_waits_for_continuation_5m_bar(tmp_path):
    """Long and short must behave the same: with continuation on, a fast
    breakdown cannot expire the setup before the next 5m bar completes."""
    engine, messages = make_engine(tmp_path)
    engine.enable_continuation = True
    asset = arm_short(engine, level=100.0)
    asset.confirmation_price = 99.7
    asset.confirmation_low = 99.6
    asset.confirmation_high = 100.0
    asset.confirmation_5m_ts = pd.Timestamp("2026-10-22T09:40:00")
    asset.min_extension = 99.6
    asset.armed_time = datetime.datetime(2026, 10, 22, 9, 45)
    engine.atr_history["QQQ"] = [1.0] * 14
    seed_bars(engine, [
        bar(f"2026-10-22T09:{m:02d}:00", 100.2, 100.3, 99.6, 99.8) for m in range(30, 45)
    ])
    # 09:45 1m bar runs 2 ATR below the confirmation close mid-candle.
    b = bar("2026-10-22T09:45:00", 99.7, 99.7, 97.6, 97.8)
    engine._append_bar("QQQ", _normalize_bar(b))
    engine._check_retest_and_entry(asset, _normalize_bar(b), 99.9, 1.0)
    assert asset.state == StrategyState.ARMED_A
    assert not any("Setup expired: price extended" in m for m in messages)


def test_breakeven_lock_exits_on_1m_close_through_entry(tmp_path):
    engine, messages = make_engine(tmp_path, breakeven_at_r=1.0)
    asset = position(engine, long=True)
    asset.initial_risk_points = 0.50
    asset.hard_stop_price = 99.50
    asset.target_hod_lod = 105.0
    asset.target_t2 = 106.0
    engine.atr_history["QQQ"] = [1.0] * 14
    seed_bars(engine, [
        bar(f"2026-10-22T09:{m:02d}:00", 100.0, 100.1, 99.9, 100.0) for m in range(30, 46)
    ])
    # +1.0R print (100.50): lock to breakeven, still open.
    engine._manage_position(
        asset, bar("2026-10-22T09:46:00", 100.1, 100.55, 100.1, 100.4), 100.0, 100.0, 1.0
    )
    assert asset.be_locked and asset.stop_price == pytest.approx(100.0)
    assert asset.state == StrategyState.IN_POSITION
    # 1m close below entry: exit at breakeven, not a failed setup.
    engine._manage_position(
        asset, bar("2026-10-22T09:47:00", 100.3, 100.3, 99.9, 99.95), 100.0, 100.0, 1.0
    )
    assert asset.state == StrategyState.IDLE
    assert any("TRADE CLOSED (BREAKEVEN_STOP)" in m for m in messages)


def test_breakeven_lock_off_by_default(tmp_path):
    engine, messages = make_engine(tmp_path)
    asset = position(engine, long=True)
    asset.initial_risk_points = 0.50
    asset.target_hod_lod = 105.0
    engine.atr_history["QQQ"] = [1.0] * 14
    seed_bars(engine, [
        bar(f"2026-10-22T09:{m:02d}:00", 100.0, 100.1, 99.9, 100.0) for m in range(30, 46)
    ])
    engine._manage_position(
        asset, bar("2026-10-22T09:46:00", 100.1, 100.55, 100.1, 100.4), 100.0, 100.0, 1.0
    )
    engine._manage_position(
        asset, bar("2026-10-22T09:47:00", 100.3, 100.3, 99.97, 99.98), 100.0, 100.0, 1.0
    )
    assert not asset.be_locked
    assert asset.state == StrategyState.IN_POSITION
