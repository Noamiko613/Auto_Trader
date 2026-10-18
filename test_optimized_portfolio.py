import pandas as pd
import backtrader as bt
from src.strategy.premarket_retest import PremarketRetestStrategy
from src.data_feed import PremarketDataFeed
from src.data_feed.databento_feed import process_intraday_dataframe

config = {
    'QQQ': {'enable_type_b': False, 'confluence': False, 'direction': 'both', 'max_loss': 0.0},
    'AMD': {'enable_type_b': True, 'confluence': False, 'direction': 'both', 'max_loss': 0.0},
    'AAPL': {'enable_type_b': False, 'confluence': False, 'direction': 'long_only', 'max_loss': 100.0},
    'SPY': {'enable_type_b': True, 'confluence': True, 'direction': 'long_only', 'max_loss': 0.0},
}

total_net = 0.0
total_t = 0
total_w = 0

print("\n" + "="*70)
print("OPTIMIZED ASSET-SPECIFIC CONFIGURATION TEST (DATABENTO 60-DAY)")
print("="*70)

for sym, cfg in config.items():
    f = f'data/databento/{sym}_DBEQ.BASIC_60d_1m.csv'
    df = pd.read_csv(f, parse_dates=True, index_col=0)
    processed = process_intraday_dataframe(df, symbol=sym)

    cerebro = bt.Cerebro()
    data0 = PremarketDataFeed(dataname=processed, name=f'{sym}_1m')
    cerebro.adddata(data0)
    cerebro.resampledata(data0, timeframe=bt.TimeFrame.Minutes, compression=5, name=f'{sym}_5m')
    cerebro.addstrategy(
        PremarketRetestStrategy,
        enable_type_b=cfg['enable_type_b'],
        require_confluence_for_type_a=cfg['confluence'],
        direction_filter=cfg.get('direction', 'both'),
        max_loss_per_trade=cfg.get('max_loss', 0.0),
        contract_mode='itm',
        contracts=2
    )
    strats = cerebro.run()
    st = strats[0]
    tdf = pd.DataFrame(st.trade_records)
    if len(tdf) > 0:
        pnl = float(tdf['option_net_pnl'].sum())
        wr = float((tdf['option_net_pnl'] > 0).mean() * 100.0)
        w = int((tdf['option_net_pnl'] > 0).sum())
        n = int(len(tdf))
        total_net += pnl
        total_t += n
        total_w += w
        print(f"{sym:<5}: {n:>2} trades | WR: {wr:>5.1f}% | Net PnL: ${pnl:>9.2f}")

print("-"*70)
print(f"OPTIMIZED PORTFOLIO: {total_t} trades | WR: {total_w/total_t*100.0:.1f}% | Net PnL: ${total_net:>9.2f}")
print("="*70)
