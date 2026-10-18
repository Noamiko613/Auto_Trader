import os
import datetime
import pandas as pd
import yfinance as yf
import backtrader as bt


class PremarketDataFeed(bt.feeds.PandasData):
    """
    PandasData feed with custom lines for Premarket High, Premarket Low,
    Day Open (at 09:30), Previous Day Close, Daily ATR, and 5-min ATR.
    """
    lines = ('pmh', 'pml', 'day_open', 'prior_close', 'daily_atr', 'atr5m')
    params = (
        ('pmh', -1),
        ('pml', -1),
        ('day_open', -1),
        ('prior_close', -1),
        ('daily_atr', -1),
        ('atr5m', -1),
    )


def load_intraday_data(
    symbol: str = "SPY",
    days: int = 30,
    csv_path: str = None,
    cache_dir: str = "data",
    rth_only: bool = True
) -> pd.DataFrame:
    """
    Loads 1-minute intraday data with premarket high/low calculated.
    Fetches data in 7-day chunks to comply with Yahoo Finance 1-min API limits.
    """
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{symbol}_{days}d_1m.csv")

    if csv_path and os.path.exists(csv_path):
        df = pd.read_csv(csv_path, parse_dates=True, index_col=0)
    elif os.path.exists(cache_file):
        df = pd.read_csv(cache_file, parse_dates=True, index_col=0)
    else:
        # Fetch in 7-day chunks backwards from today
        now = datetime.datetime.now()
        chunks = []
        days_fetched = 0
        current_end = now

        while days_fetched < days:
            chunk_days = min(7, days - days_fetched)
            chunk_start = current_end - datetime.timedelta(days=chunk_days)
            start_str = chunk_start.strftime('%Y-%m-%d')
            end_str = current_end.strftime('%Y-%m-%d')

            raw = yf.download(symbol, start=start_str, end=end_str, interval="1m", prepost=True, progress=False)
            if not raw.empty:
                if isinstance(raw.columns, pd.MultiIndex):
                    raw.columns = raw.columns.get_level_values(0)
                clean_chunk = raw[['Open', 'High', 'Low', 'Close', 'Volume']].dropna().copy()
                chunks.append(clean_chunk)

            current_end = chunk_start
            days_fetched += chunk_days

        if not chunks:
            raise ValueError(f"Failed to download intraday data for {symbol}.")

        df = pd.concat(chunks).sort_index()
        # Remove duplicate timestamps
        df = df[~df.index.duplicated(keep='first')]
        df.to_csv(cache_file)

    # Standardize column names to lowercase
    df.columns = [c.lower() for c in df.columns]

    # Convert index to timezone-naive datetime in Eastern Time
    if df.index.tz is not None:
        df.index = df.index.tz_convert('America/New_York').tz_localize(None)

    # Calculate premarket metrics per day
    processed_dfs = []
    daily_groups = df.groupby(df.index.date)
    dates = list(daily_groups.groups.keys())

    # Daily stats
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
        rth_bars = day_df.between_time('09:30', '16:00').copy() if rth_only else day_df.copy()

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
        raise ValueError(f"No trading data processed for {symbol}.")

    combined_df = pd.concat(processed_dfs).sort_index()
    return combined_df
