import datetime
import pytest
import pandas as pd
import backtrader as bt
from src.execution.options_model import OptionsFrictionModel, FrictionScenario
from src.indicators.session_vwap import SessionVWAP
from src.strategy.state_machine import StrategyState, SetupType, TradeDirection
from src.data_feed.intraday_feed import PremarketDataFeed
from src.strategy.premarket_retest import PremarketRetestStrategy


def test_options_friction_model_mid():
    """Verify mid-friction calculations match §6 of the Automation Report ($46.30 benchmark)."""
    model = OptionsFrictionModel(
        scenario=FrictionScenario.MID,
        initial_premium=120.0,
        contract_delta=0.50,
        planned_risk=50.0
    )

    # Winning trade: +$2.00 underlying move on SPY, 60 minutes hold time
    res_win = model.calculate_option_pnl(underlying_pnl_points=2.0, hold_time_minutes=60.0, is_winner=True)
    assert res_win["gross_pnl"] == 100.0
    assert round(res_win["net_pnl"], 2) == 60.70
    assert round(res_win["r_multiple"], 2) == 1.21

    # Losing trade: -$1.00 underlying move (stop hit), 30 minutes hold
    res_loss = model.calculate_option_pnl(underlying_pnl_points=-1.0, hold_time_minutes=30.0, is_winner=False)
    assert res_loss["gross_pnl"] == -50.0
    assert round(res_loss["net_pnl"], 2) == -88.80
    assert round(res_loss["r_multiple"], 2) == -1.78


def test_session_vwap_reset():
    """Verify SessionVWAP resets each day at 09:30."""
    dates = pd.date_range('2026-10-12 09:25', periods=10, freq='1min')
    df = pd.DataFrame({
        'open': [100.0] * 10,
        'high': [101.0] * 10,
        'low': [99.0] * 10,
        'close': [100.0] * 10,
        'volume': [1000] * 10,
        'pmh': [102.0] * 10,
        'pml': [98.0] * 10,
        'day_open': [100.0] * 10,
        'prior_close': [100.0] * 10,
        'daily_atr': [2.0] * 10,
        'atr5m': [0.40] * 10
    }, index=dates)

    cerebro = bt.Cerebro()
    data = PremarketDataFeed(dataname=df)
    cerebro.adddata(data)

    class VWAPTestStrat(bt.Strategy):
        def __init__(self):
            self.vwap = SessionVWAP(self.data)
            self.values = []

        def next(self):
            self.values.append((self.data.datetime.time(0), self.vwap[0]))

    cerebro.addstrategy(VWAPTestStrat)
    res = cerebro.run()
    values = res[0].values
    t_0930 = datetime.time(9, 30)
    v_0930 = [v for t, v in values if t == t_0930][0]
    assert v_0930 == 100.0


def test_confluence_setup_classification():
    """Verify breakout confirmation and retest entry classification."""
    dates = pd.date_range('2026-10-12 09:30', periods=25, freq='1min')
    prices = [
        # 09:30 - 09:34 (5 bars): Establishing around 100
        100.0, 100.1, 100.2, 100.1, 100.3,
        # 09:35 - 09:39 (5 bars): Breakout over PMH=100.50
        100.6, 100.8, 101.0, 101.2, 101.1,
        # 09:40 - 09:44 (5 bars): Retest wick touch to 100.52 and bounce
        100.9, 100.7, 100.52, 100.7, 100.9,
        # 09:45 - 09:54 (10 bars): Run to HOD
        101.2, 101.4, 101.5, 101.6, 101.7, 101.8, 101.9, 102.0, 102.1, 102.2
    ]

    df = pd.DataFrame({
        'open': prices,
        'high': [p + 0.10 for p in prices],
        'low': [p - 0.05 for p in prices],
        'close': prices,
        'volume': [2000] * 25,
        'pmh': [100.50] * 25,
        'pml': [99.00] * 25,
        'day_open': [100.00] * 25,
        'prior_close': [99.80] * 25,
        'daily_atr': [1.50] * 25,
        'atr5m': [0.40] * 25
    }, index=dates)

    cerebro = bt.Cerebro()
    data0 = PremarketDataFeed(dataname=df, name="m1")
    cerebro.adddata(data0)
    cerebro.resampledata(data0, timeframe=bt.TimeFrame.Minutes, compression=5, name="m5")

    cerebro.addstrategy(
        PremarketRetestStrategy,
        min_pm_range_mult=0.1,
        entry_window_start=datetime.time(9, 35),
        min_relative_volume=0.0,
        rejection_buffer_atr=0.0,
        require_rejection_candle=False,
        print_log=False
    )

    strats = cerebro.run()
    strat = strats[0]

    assert len(strat.setup_records) >= 1
    first_setup = strat.setup_records[0]
    assert first_setup["confirmed"] is True
    assert first_setup["direction"] == "LONG"
