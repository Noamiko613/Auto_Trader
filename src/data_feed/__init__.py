"""Data feed module for intraday, premarket, and Alpaca data."""
from .alpaca_feed import (
    is_alpaca_configured,
    get_alpaca_clients,
    fetch_alpaca_stock_bars,
    fetch_alpaca_option_bars,
    format_occ_symbol
)
from .databento_feed import (
    is_databento_configured,
    get_databento_client,
    fetch_databento_stock_bars,
    fetch_databento_option_bars
)


def __getattr__(name):
    """Import backtrader-backed feeds only when a backtest actually asks for them.

    The live daemon imports ``src.data_feed.alpaca_feed`` and must not require
    the backtest-only ``backtrader`` package just to start.
    """
    if name in ("load_intraday_data", "PremarketDataFeed"):
        from .intraday_feed import load_intraday_data, PremarketDataFeed
        return {
            "load_intraday_data": load_intraday_data,
            "PremarketDataFeed": PremarketDataFeed,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "load_intraday_data",
    "PremarketDataFeed",
    "is_alpaca_configured",
    "get_alpaca_clients",
    "fetch_alpaca_stock_bars",
    "fetch_alpaca_option_bars",
    "format_occ_symbol",
    "is_databento_configured",
    "get_databento_client",
    "fetch_databento_stock_bars",
    "fetch_databento_option_bars"
]
