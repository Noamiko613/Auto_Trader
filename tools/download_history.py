"""Download long 1-minute history (incl. premarket) from Alpaca for replay backtests.

Usage:
    python tools/download_history.py --symbols QQQ SPY --start 2025-11-01 --end 2026-11-25

Writes data/history/<SYMBOL>_1m.csv with ET-naive timestamps. Uses the SIP feed
(Alpaca allows historical SIP bars older than 15 minutes on the free plan) and
falls back to IEX if SIP is refused.
"""
import argparse
import datetime as dt
import os
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from src.data_feed.alpaca_feed import get_alpaca_clients  # noqa: E402


def fetch_daily(symbol: str, start: dt.date, end: dt.date, feed_name: str) -> pd.DataFrame:
    """Split/dividend-adjusted daily bars (crypto pairs like BTC/USD supported)."""
    from alpaca.data.timeframe import TimeFrame

    if "/" in symbol:
        from alpaca.data.historical.crypto import CryptoHistoricalDataClient
        from alpaca.data.requests import CryptoBarsRequest

        raw = CryptoHistoricalDataClient().get_crypto_bars(CryptoBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame.Day,
            start=dt.datetime.combine(start, dt.time(0), tzinfo=dt.timezone.utc),
            end=dt.datetime.combine(end, dt.time(0), tzinfo=dt.timezone.utc))).df
    else:
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest

        client, _ = get_alpaca_clients()
        raw = client.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame.Day,
            start=dt.datetime.combine(start, dt.time(0), tzinfo=dt.timezone.utc),
            end=dt.datetime.combine(end, dt.time(0), tzinfo=dt.timezone.utc),
            adjustment=Adjustment.ALL,
            feed=DataFeed.SIP if feed_name == "sip" else DataFeed.IEX)).df
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.index, pd.MultiIndex):
        raw = raw.reset_index(level=0, drop=True)
    df = raw[["open", "high", "low", "close", "volume"]].sort_index()
    df.index = df.index.tz_convert("America/New_York").tz_localize(None).normalize()
    df.index.name = "date"
    return df[~df.index.duplicated(keep="last")]


def fetch(symbol: str, start: dt.date, end: dt.date, feed_name: str) -> pd.DataFrame:
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    client, _ = get_alpaca_clients()
    feed = DataFeed.SIP if feed_name == "sip" else DataFeed.IEX
    frames = []
    cur = start
    while cur < end:
        nxt = min(end, cur + dt.timedelta(days=30))
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame(1, TimeFrameUnit.Minute),
            start=dt.datetime.combine(cur, dt.time(0, 0), tzinfo=dt.timezone.utc),
            end=dt.datetime.combine(nxt, dt.time(0, 0), tzinfo=dt.timezone.utc),
            feed=feed,
        )
        raw = client.get_stock_bars(req).df
        if raw is not None and not raw.empty:
            if isinstance(raw.index, pd.MultiIndex):
                raw = raw.reset_index(level=0, drop=True)
            frames.append(raw[["open", "high", "low", "close", "volume"]])
        cur = nxt
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames).sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df.index = df.index.tz_convert("America/New_York").tz_localize(None)
    df.index.name = "timestamp"
    # Keep 04:00-16:00 ET only.
    mins = df.index.hour * 60 + df.index.minute
    return df[(mins >= 4 * 60) & (mins < 16 * 60)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    ap.add_argument("--start", default="2025-11-01")
    ap.add_argument("--end", default=dt.date.today().isoformat())
    ap.add_argument("--feed", choices=["sip", "iex"], default="sip")
    ap.add_argument("--out", default="data/history")
    ap.add_argument("--timeframe", choices=["1m", "day"], default="1m")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    start = dt.date.fromisoformat(args.start)
    end = dt.date.fromisoformat(args.end)
    for sym in args.symbols:
        if args.timeframe == "day":
            df = fetch_daily(sym, start, end, args.feed)
            path = out / f"{sym.replace('/', '-')}_1d.csv"
            df.to_csv(path)
            print(f"[{sym}] {len(df):,} daily bars -> {path}")
            continue
        try:
            df = fetch(sym, start, end, args.feed)
        except Exception as e:  # SIP refused -> IEX
            if args.feed == "sip":
                print(f"[{sym}] SIP failed ({e}); retrying with IEX")
                df = fetch(sym, start, end, "iex")
            else:
                raise
        path = out / f"{sym}_1m.csv"
        df.to_csv(path)
        days = df.index.normalize().nunique() if not df.empty else 0
        print(f"[{sym}] {len(df):,} bars, {days} days -> {path}")


if __name__ == "__main__":
    main()
