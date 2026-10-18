import os
import datetime
from pathlib import Path
import pandas as pd
from dotenv import load_dotenv

# Load environment variables from .env
load_dotenv()

ALPACA_API_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET_KEY = os.getenv("ALPACA_SECRET_KEY", "")
ALPACA_PAPER = os.getenv("ALPACA_PAPER", "true").lower() == "true"


def is_alpaca_configured() -> bool:
    """Checks whether real Alpaca API credentials have been provided in .env."""
    return bool(
        ALPACA_API_KEY
        and ALPACA_SECRET_KEY
        and "YOUR_ALPACA" not in ALPACA_API_KEY
        and "YOUR_ALPACA" not in ALPACA_SECRET_KEY
    )


def get_alpaca_clients():
    """Initializes and returns Alpaca Stock and Option clients."""
    if not is_alpaca_configured():
        raise ValueError(
            "Alpaca API credentials not found or not configured in .env.\n"
            "Please open .env and set your ALPACA_API_KEY and ALPACA_SECRET_KEY."
        )

    from alpaca.data.historical.stock import StockHistoricalDataClient
    from alpaca.data.historical.option import OptionHistoricalDataClient

    stock_client = StockHistoricalDataClient(
        api_key=ALPACA_API_KEY,
        secret_key=ALPACA_SECRET_KEY
    )

    option_client = OptionHistoricalDataClient(
        api_key=ALPACA_API_KEY,
        secret_key=ALPACA_SECRET_KEY
    )

    return stock_client, option_client


def format_occ_symbol(underlying: str, expiry: datetime.date, right: str, strike: float) -> str:
    """
    Formats standard OCC option symbol (e.g. SPY 2026-10-16 $580.00 Call -> SPY261016C00580000).
    """
    underlying_clean = underlying.upper().ljust(6)
    yy = expiry.strftime("%y")
    mm = expiry.strftime("%m")
    dd = expiry.strftime("%d")
    r = "C" if right.upper().startswith("C") else "P"
    strike_int = int(round(strike * 1000))
    strike_str = f"{strike_int:08d}"
    return f"{underlying_clean.strip()}{yy}{mm}{dd}{r}{strike_str}"


def fetch_alpaca_stock_bars(
    symbol: str = "SPY",
    days: int = 28,
    cache_dir: str = "data/alpaca"
) -> pd.DataFrame:
    """
    Fetches 1-minute historical stock/ETF bars from Alpaca API with premarket hours,
    calculates PMH/PML, day open, prior close, and ATR.
    """
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{symbol}_{days}d_1m.csv")

    if os.path.exists(cache_file):
        df = pd.read_csv(cache_file, parse_dates=True, index_col=0)
    else:
        stock_client, _ = get_alpaca_clients()
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from alpaca.data.enums import DataFeed

        now = datetime.datetime.now(datetime.timezone.utc)
        start_time = now - datetime.timedelta(days=days)

        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame(amount=1, unit=TimeFrameUnit.Minute),
            start=start_time,
            end=now,
            feed=DataFeed.IEX   # Free tier uses IEX feed (SIP requires paid subscription)
        )

        bars = stock_client.get_stock_bars(req)
        raw_df = bars.df

        if isinstance(raw_df.index, pd.MultiIndex):
            raw_df = raw_df.reset_index(level=0, drop=True)

        df = raw_df[['open', 'high', 'low', 'close', 'volume']].copy()
        df.to_csv(cache_file)

    # Standardize column names
    df.columns = [c.lower() for c in df.columns]

    # Convert index to America/New_York naive datetime
    if df.index.tz is not None:
        df.index = df.index.tz_convert('America/New_York').tz_localize(None)

    # Calculate premarket statistics per trading day
    processed_dfs = []
    daily_groups = df.groupby(df.index.date)
    dates = list(daily_groups.groups.keys())

    daily_stats = {}
    for d, group in daily_groups:
        h = group['high'].max()
        l = group['low'].min()
        c = group['close'].iloc[-1]
        daily_stats[d] = {'high': h, 'low': l, 'close': c, 'range': h - l}

    stats_df = pd.DataFrame.from_dict(daily_stats, orient='index')
    if len(stats_df) > 1:
        stats_df['tr'] = stats_df['range']
        stats_df['atr14'] = stats_df['tr'].rolling(min(14, len(stats_df)), min_periods=1).mean()
    else:
        stats_df['atr14'] = stats_df['range']

    prev_close = None
    for i, d in enumerate(dates):
        day_df = daily_groups.get_group(d).copy()
        
        # Premarket window: 04:00 - 09:29
        pm_bars = day_df.between_time('04:00', '09:29')
        if len(pm_bars) > 0:
            pmh = pm_bars['high'].max()
            pml = pm_bars['low'].min()
        else:
            first_bar = day_df.iloc[0]
            pmh = first_bar['high']
            pml = first_bar['low']

        day_prior_close = prev_close if prev_close is not None else day_df['open'].iloc[0]
        d_atr = stats_df.loc[d, 'atr14'] if d in stats_df.index else (pmh - pml)

        # Regular Trading Hours (09:30 - 16:00)
        rth_bars = day_df.between_time('09:30', '16:00').copy()

        if len(rth_bars) > 0:
            day_open_val = rth_bars['open'].iloc[0]
            tr = (rth_bars['high'] - rth_bars['low']).rolling(14, min_periods=1).mean()
            atr_5m_val = tr * 2.236
            atr_5m_val = atr_5m_val.bfill().fillna(max(0.30, d_atr * 0.12))

            rth_bars['pmh'] = pmh
            rth_bars['pml'] = pml
            rth_bars['day_open'] = day_open_val
            rth_bars['prior_close'] = day_prior_close
            rth_bars['daily_atr'] = d_atr
            rth_bars['atr5m'] = atr_5m_val
            processed_dfs.append(rth_bars)

            prev_close = rth_bars['close'].iloc[-1]
        else:
            prev_close = day_df['close'].iloc[-1]

    if not processed_dfs:
        raise ValueError(f"No trading data processed from Alpaca for {symbol}.")

    combined_df = pd.concat(processed_dfs).sort_index()
    return combined_df


def fetch_alpaca_option_bars(
    contract_symbol: str,
    start_date: datetime.date,
    end_date: datetime.date,
    cache_dir: str = "data/alpaca/options"
) -> pd.DataFrame:
    """
    Fetches real historical 1-minute option bars for an OCC contract symbol from Alpaca API.
    """
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{contract_symbol}.csv")

    if os.path.exists(cache_file):
        return pd.read_csv(cache_file, parse_dates=True, index_col=0)

    _, option_client = get_alpaca_clients()
    from alpaca.data.requests import OptionBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    start_dt = datetime.datetime.combine(start_date, datetime.time(9, 30), tzinfo=datetime.timezone.utc)
    end_dt = datetime.datetime.combine(end_date, datetime.time(16, 0), tzinfo=datetime.timezone.utc)

    req = OptionBarsRequest(
        symbol_or_symbols=contract_symbol,
        timeframe=TimeFrame(amount=1, unit=TimeFrameUnit.Minute),
        start=start_dt,
        end=end_dt
    )

    bars = option_client.get_option_bars(req)
    raw_df = bars.df

    if isinstance(raw_df.index, pd.MultiIndex):
        raw_df = raw_df.reset_index(level=0, drop=True)

    df = raw_df[['open', 'high', 'low', 'close', 'volume']].copy()
    df.to_csv(cache_file)
    return df
