import pytest
import pandas as pd
import datetime
from src.data_feed.databento_feed import (
    is_databento_configured,
    process_intraday_dataframe
)


def test_is_databento_configured_detection(monkeypatch):
    monkeypatch.setattr("src.data_feed.databento_feed.DATABENTO_API_KEY", "YOUR_DATABENTO_API_KEY_HERE")
    assert not is_databento_configured()

    monkeypatch.setattr("src.data_feed.databento_feed.DATABENTO_API_KEY", "")
    assert not is_databento_configured()

    monkeypatch.setattr("src.data_feed.databento_feed.DATABENTO_API_KEY", "db-real-test-key-12345")
    assert is_databento_configured()


def test_process_intraday_dataframe_indicators():
    # Build a 2-day synthetic 1-minute dataset with Premarket (04:00 - 09:29) and RTH (09:30 - 16:00)
    idx_day1_pm = pd.date_range("2026-10-01 08:00:00", "2026-10-01 09:29:00", freq="1min", tz="America/New_York")
    idx_day1_rth = pd.date_range("2026-10-01 09:30:00", "2026-10-01 16:00:00", freq="1min", tz="America/New_York")
    
    idx_day2_pm = pd.date_range("2026-10-02 08:00:00", "2026-10-02 09:29:00", freq="1min", tz="America/New_York")
    idx_day2_rth = pd.date_range("2026-10-02 09:30:00", "2026-10-02 16:00:00", freq="1min", tz="America/New_York")

    full_idx = idx_day1_pm.append([idx_day1_rth, idx_day2_pm, idx_day2_rth])
    df = pd.DataFrame(index=full_idx)
    df["open"] = 500.0
    df["high"] = 502.0
    df["low"] = 499.0
    df["close"] = 501.0
    df["volume"] = 1000

    # Specifically set PMH and PML on Day 2 premarket
    df.loc["2026-10-02 08:30:00", "high"] = 510.0
    df.loc["2026-10-02 08:45:00", "low"] = 490.0

    processed = process_intraday_dataframe(df, symbol="SPY")

    assert not processed.empty
    # RTH rows only (09:30 - 16:00)
    assert all(processed.index.time >= datetime.time(9, 30))
    assert all(processed.index.time <= datetime.time(16, 0))

    # Check that PMH and PML lines were correctly computed and attached
    day2_bars = processed.loc["2026-10-02"]
    assert (day2_bars["pmh"] == 510.0).all()
    assert (day2_bars["pml"] == 490.0).all()
    assert "daily_atr" in day2_bars.columns
    assert "atr5m" in day2_bars.columns
    assert "day_open" in day2_bars.columns
