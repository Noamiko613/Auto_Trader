"""Unit tests for TradeLogger and LiveTradingEngine trade logging integration."""
import os
import sys
import shutil
import tempfile
import datetime
import pytest

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.execution.trade_logger import TradeLogger
from src.execution.live_engine import LiveTradingEngine
from src.strategy.state_machine import StrategyState



@pytest.fixture
def temp_log_dir():
    d = tempfile.mkdtemp()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_trade_logger_lifecycle(temp_log_dir):
    """Test full per-trade lifecycle logging: Entry -> Trim -> Trail -> Exit."""
    logger = TradeLogger(log_dir=temp_log_dir)

    entry_time = datetime.datetime(2026, 10, 21, 9, 42, 0)
    trade_id = logger.start_trade(
        symbol="QQQ",
        direction="LONG",
        contract_symbol="QQQ261023C00495000",
        contract_type="CALL",
        setup_type="TYPE_A",
        entry_time=entry_time,
        entry_underlying_price=495.10,
        entry_option_price=2.50,
        initial_contracts=2,
        entry_reason="Confirmed breakout above PMH $494.80 with clean retest holding above level",
        retest_level=494.80,
        stop_price=494.35,
        target_t1=495.90,
        target_t2=496.70
    )

    assert trade_id in logger.trades
    trade = logger.trades[trade_id]
    assert trade.status == "OPEN"
    assert trade.symbol == "QQQ"
    assert trade.direction == "LONG"
    assert trade.capital_invested == 500.0  # 2.50 * 100 * 2
    assert len(trade.events) == 1

    # Record T1 Trim
    trim_time = datetime.datetime(2026, 10, 21, 9, 51, 0)
    logger.record_trim(
        trade_id=trade_id,
        trim_time=trim_time,
        trim_underlying_price=495.92,
        trim_option_price=3.05,
        trim_qty=1,
        trim_reason="Hit T1 morning HOD target",
        banked_trim_pnl=55.0  # (3.05 - 2.50) * 100 * 1
    )

    trade = logger.trades[trade_id]
    assert trade.trimmed is True
    assert trade.banked_trim_pnl == 55.0
    assert trade.stop_price == 495.10  # moved to breakeven
    assert len(trade.events) == 2

    # Record Trailing stop move
    trail_time = datetime.datetime(2026, 10, 21, 9, 58, 0)
    logger.record_event(
        trade_id=trade_id,
        timestamp=trail_time,
        event_type="TRAIL_STOP",
        description="Trailing stop raised to $495.80"
    )
    assert len(trade.events) == 3

    # Close trade (T2 hit)
    exit_time = datetime.datetime(2026, 10, 21, 10, 4, 0)
    logger.close_trade(
        trade_id=trade_id,
        exit_time=exit_time,
        exit_underlying_price=496.72,
        exit_option_price=3.40,
        exit_reason="T2_TARGET_HIT",
        detailed_exit_reason="Full 1.5x Premarket Range Extension target reached at $496.70",
        runner_pnl=90.0,  # (3.40 - 2.50) * 100 * 1
        remaining_qty=1
    )

    trade = logger.trades[trade_id]
    assert trade.status == "CLOSED"
    assert trade.result == "WIN"
    assert trade.is_winner is True
    assert trade.total_net_pnl == 145.0  # 55 banked + 90 runner
    assert trade.return_pct == 29.0  # 145 / 500 * 100
    assert trade.hold_duration_minutes == 22.0
    assert trade.underlying_points == 1.62
    assert trade.exit_reason == "T2_TARGET_HIT"

    # Verify log files exist and contain per-trade information
    txt_path = os.path.join(temp_log_dir, "trade_log.txt")
    json_path = os.path.join(temp_log_dir, "trades.json")
    csv_path = os.path.join(temp_log_dir, "trades.csv")

    assert os.path.exists(txt_path)
    assert os.path.exists(json_path)
    assert os.path.exists(csv_path)

    with open(txt_path, "r", encoding="utf-8") as f:
        txt_content = f.read()

    # Verify all details are present in the human-readable per-trade journal
    assert "AUTO_TRADER OFFICIAL TRADE JOURNAL" in txt_content
    assert trade_id in txt_content
    assert "QQQ261023C00495000" in txt_content
    assert "WIN ✅" in txt_content
    assert "+$145.00" in txt_content
    assert "ENTRY DECISION & EXECUTION" in txt_content
    assert "POSITION LIFECYCLE & DECISION TIMELINE" in txt_content
    assert "FINAL OUTCOME & RESULTS" in txt_content
    assert "T2_TARGET_HIT" in txt_content
    assert "Confirmed breakout above PMH $494.80" in txt_content

    # Verify stats calculation
    stats = logger.get_stats()
    assert stats["total_trades"] == 1
    assert stats["wins"] == 1
    assert stats["losses"] == 0
    assert stats["win_rate"] == 100.0
    assert stats["total_pnl"] == 145.0


def test_live_engine_integration_with_trade_logger(temp_log_dir):
    """Test that LiveTradingEngine interacts correctly with TradeLogger in dry-run mode."""
    engine = LiveTradingEngine(
        symbols=["QQQ"],
        contract_mode="itm",
        paper=True,
        dry_run=True,
        contracts=2
    )
    # Point engine logger to temp dir
    engine.trade_logger = TradeLogger(log_dir=temp_log_dir)

    asset = engine.assets["QQQ"]
    asset.pmh = 494.80
    asset.pml = 492.00
    asset.day_open = 493.50

    base_time = datetime.datetime(2026, 10, 21, 9, 36, 0)

    # 1. Trigger confirmation bar
    bar_confirm = {
        "timestamp": base_time,
        "open": 494.50,
        "high": 495.20,
        "low": 494.40,
        "close": 495.10,
        "volume": 25000.0
    }
    # Feed into engine
    for i in range(6):
        t = base_time + datetime.timedelta(minutes=i)
        b = {
            "timestamp": t,
            "open": 494.0 + i * 0.1,
            "high": 494.5 + i * 0.1,
            "low": 493.8 + i * 0.1,
            "close": 494.2 + i * 0.1,
            "volume": 10000.0
        }
        engine.on_new_bar("QQQ", b)

    # Directly verify entry execution
    entry_bar_time = datetime.datetime(2026, 10, 21, 9, 45, 0)
    engine._execute_entry(asset, fill_price=495.00, level=494.80, bar_time=entry_bar_time)

    assert asset.state == StrategyState.IN_POSITION
    assert asset.trade_id is not None
    assert asset.trade_id in engine.trade_logger.trades

    # Verify open trade in logger
    trade = engine.trade_logger.trades[asset.trade_id]
    assert trade.status == "OPEN"
    assert trade.symbol == "QQQ"
    assert trade.direction == "LONG"
    assert trade.entry_underlying_price == 495.00

    # 2. Simulate T1 hit
    bar_t1 = {
        "timestamp": entry_bar_time + datetime.timedelta(minutes=5),
        "open": 495.20,
        "high": asset.target_hod_lod + 0.10,
        "low": 495.10,
        "close": asset.target_hod_lod + 0.05,
        "volume": 15000.0
    }
    engine._manage_position(asset, bar_t1, vwap=494.80, ema9=495.10, atr=0.50)

    assert asset.t1_hit is True
    assert asset.contracts_open == 1
    assert trade.trimmed is True

    # 3. Simulate T2 target exit
    bar_t2 = {
        "timestamp": entry_bar_time + datetime.timedelta(minutes=10),
        "open": asset.target_t2,
        "high": asset.target_t2 + 0.20,
        "low": asset.target_t2 - 0.05,
        "close": asset.target_t2 + 0.10,
        "volume": 20000.0
    }
    engine._manage_position(asset, bar_t2, vwap=495.00, ema9=495.30, atr=0.50)

    # Position should now be closed
    assert asset.state == StrategyState.IDLE
    assert asset.contracts_open == 0
    assert trade.status == "CLOSED"
    assert trade.result == "WIN"
    assert trade.exit_reason == "T2_TARGET_HIT"

    # Verify trade log file written to disk
    log_file = os.path.join(temp_log_dir, "trade_log.txt")
    assert os.path.exists(log_file)
    with open(log_file, "r", encoding="utf-8") as f:
        content = f.read()
    assert "TRADE #001" in content
    assert "T2_TARGET_HIT" in content
    assert "WIN ✅" in content
