import os
import datetime
from pathlib import Path
import pandas as pd
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

DATABENTO_API_KEY = os.getenv("DATABENTO_API_KEY", "")


def is_databento_configured() -> bool:
    """Checks whether real Databento API credentials have been provided in .env."""
    return bool(
        DATABENTO_API_KEY
        and "YOUR_DATABENTO" not in DATABENTO_API_KEY
        and len(DATABENTO_API_KEY.strip()) > 5
    )


def get_databento_client():
    """Initializes and returns Databento Historical client."""
    if not is_databento_configured():
        raise ValueError(
            "Databento API key not found or not configured in .env.\n"
            "Please open .env and set your DATABENTO_API_KEY=db-xxxxxxxxxxxxxxxxx\n"
            "Get your key at: https://databento.com/"
        )

    import databento as db
    return db.Historical(key=DATABENTO_API_KEY)


def fetch_databento_stock_bars(
    symbol: str = "SPY",
    days: int = 60,
    dataset: str = "DBEQ.BASIC",
    cache_dir: str = "data/databento"
) -> pd.DataFrame:
    """
    Fetches 1-minute historical stock/ETF bars from Databento with premarket hours,
    caches to local disk, and computes PMH/PML, day open, prior close, and ATR.

    Supported datasets:
      - 'DBEQ.BASIC' (Databento Equities Basic - consolidated BBO/trades from major venues)
      - 'EQUS.SIP' (Consolidated SIP tape)
      - 'XNAS.ITCH' (Nasdaq total order book / executions)
    """
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{symbol}_{dataset}_{days}d_1m.csv")

    if os.path.exists(cache_file):
        print(f"[*] Loading {symbol} ({days}d) from Databento local cache: {cache_file}")
        print(f"[+] Loaded from local disk — 0 API credits used!")
        df = pd.read_csv(cache_file, parse_dates=True, index_col=0)
    else:
        client = get_databento_client()
        
        # Get maximum available end date for the dataset to avoid 422 errors
        try:
            range_info = client.metadata.get_dataset_range(dataset=dataset)
            max_end = pd.Timestamp(range_info.get("end", datetime.datetime.now(datetime.timezone.utc)))
        except Exception:
            max_end = pd.Timestamp(datetime.datetime.now(datetime.timezone.utc))

        now_utc = pd.Timestamp(datetime.datetime.now(datetime.timezone.utc))
        query_end = min(now_utc, max_end)
        query_start = query_end - datetime.timedelta(days=days)

        start_str = query_start.strftime("%Y-%m-%dT00:00:00")
        end_str = query_end.strftime("%Y-%m-%dT%H:%M:%S")

        # Estimate cost
        try:
            est_cost = client.metadata.get_cost(
                dataset=dataset,
                symbols=symbol,
                schema="ohlcv-1m",
                start=start_str,
                end=end_str,
                stype_in="raw_symbol"
            )
            print(f"[*] Querying Databento: dataset={dataset}, symbol={symbol}, schema=ohlcv-1m ({days}d) | Est. cost: ${est_cost:.4f}")
        except Exception:
            print(f"[*] Querying Databento: dataset={dataset}, symbol={symbol}, schema=ohlcv-1m ({days}d)...")

        try:
            store = client.timeseries.get_range(
                dataset=dataset,
                symbols=symbol,
                schema="ohlcv-1m",
                start=start_str,
                end=end_str,
                stype_in="raw_symbol"
            )
        except Exception as e:
            err_str = str(e)
            if "insufficient_funds" in err_str or "402" in err_str:
                raise ValueError(
                    f"Databento error: Insufficient credits/budget.\n"
                    f"Please visit https://databento.com/portal/billing to activate your free $125 credits or set a budget limit.\n"
                    f"Original error: {err_str}"
                )
            raise e

        raw_df = store.to_df(
            price_type="float",
            pretty_ts=True,
            tz="America/New_York"
        )

        if raw_df.empty:
            raise ValueError(f"No Databento bars returned for {symbol} on dataset {dataset}.")

        # Keep standard OHLCV columns
        df = raw_df[['open', 'high', 'low', 'close', 'volume']].copy()
        df.index.name = 'timestamp'
        df = df[~df.index.duplicated(keep='first')].sort_index()

        # Cache raw data to disk
        df.to_csv(cache_file)
        print(f"[+] Successfully cached {len(df)} 1-minute bars to: {cache_file}")
        print(f"[+] All future runs for {symbol} ({days}d) will use this local file for FREE without re-downloading!")

    # Process Pre-Market Levels and Attach Indicator Metadata
    return process_intraday_dataframe(df, symbol=symbol)


def fetch_databento_option_bars(
    occ_symbol: str,
    days: int = 30,
    dataset: str = "OPRA.PILLAR",
    cache_dir: str = "data/databento/options"
) -> pd.DataFrame:
    """
    Fetches historical 1-minute option bars from Databento OPRA dataset (OPRA.PILLAR).
    """
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{occ_symbol}_{days}d_1m.csv")

    if os.path.exists(cache_file):
        print(f"[*] Loading option {occ_symbol} from local cache: {cache_file}")
        return pd.read_csv(cache_file, parse_dates=True, index_col=0)

    client = get_databento_client()
    now = datetime.datetime.now(datetime.timezone.utc)
    start_time = now - datetime.timedelta(days=days)

    print(f"[*] Querying Databento OPRA: symbol={occ_symbol}, schema=ohlcv-1m...")
    store = client.timeseries.get_range(
        dataset=dataset,
        symbols=occ_symbol,
        schema="ohlcv-1m",
        start=start_time.strftime("%Y-%m-%dT00:00:00"),
        end=now.strftime("%Y-%m-%dT%H:%M:%S"),
        stype_in="raw_symbol"
    )

    opt_df = store.to_df(price_type="float", pretty_ts=True, tz="America/New_York")
    if opt_df.empty:
        raise ValueError(f"No option bars returned from Databento for {occ_symbol}.")

    df = opt_df[['open', 'high', 'low', 'close', 'volume']].copy()
    df.index.name = 'timestamp'
    df = df[~df.index.duplicated(keep='first')].sort_index()

    df.to_csv(cache_file)
    print(f"[+] Cached {len(df)} option bars to: {cache_file}")
    return df


def process_intraday_dataframe(df: pd.DataFrame, symbol: str = "SPY") -> pd.DataFrame:
    """
    Processes a 1-minute intraday DataFrame containing premarket and RTH bars:
    - Calculates Premarket High (PMH) & Premarket Low (PML) between 04:00 and 09:29
    - Calculates Day Open and Prior Day Close
    - Calculates Daily ATR and 5-minute rolling ATR
    - Returns RTH slice (09:30 - 16:00) with all premarket indicators attached.
    """
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)

    # Ensure New York timezone
    if df.index.tz is None:
        df = df.tz_localize('America/New_York')
    else:
        df = df.tz_convert('America/New_York')

    daily_groups = df.groupby(df.index.date)
    dates = list(daily_groups.groups.keys())

    # Pre-calculate daily ATR across all days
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

    processed_dfs = []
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
        raise ValueError(f"No regular trading hours data processed from Databento for {symbol}.")

    combined_df = pd.concat(processed_dfs).sort_index()
    # Strip timezone for Backtrader compatibility
    combined_df.index = combined_df.index.tz_localize(None)
    return combined_df
