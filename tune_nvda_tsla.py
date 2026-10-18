"""Test parameter variations for NVDA and TSLA to see if they can be made profitable."""
import pandas as pd
import backtrader as bt
from src.strategy.premarket_retest import PremarketRetestStrategy
from src.data_feed import PremarketDataFeed
from src.data_feed.databento_feed import process_intraday_dataframe

def test_sym(sym, configs):
    f = f'data/databento/{sym}_DBEQ.BASIC_60d_1m.csv'
    df = pd.read_csv(f, parse_dates=True, index_col=0)
    processed = process_intraday_dataframe(df, symbol=sym)

    print(f"\n--- Testing variations for {sym} ---")
    for name, cfg in configs.items():
        cerebro = bt.Cerebro()
        data0 = PremarketDataFeed(dataname=processed, name=f'{sym}_1m')
        cerebro.adddata(data0)
        cerebro.resampledata(data0, timeframe=bt.TimeFrame.Minutes, compression=5, name=f'{sym}_5m')
        cerebro.addstrategy(
            PremarketRetestStrategy,
            enable_type_b=cfg.get('enable_type_b', True),
            require_confluence_for_type_a=cfg.get('confluence', False),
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
            n = len(tdf)
            print(f"  {name:30s}: {n:>2} trades | WR: {wr:>5.1f}% | Net: ${pnl:>8.2f}")
        else:
            print(f"  {name:30s}:  0 trades")

nvda_configs = {
    'Type A only, Both': {'enable_type_b': False, 'confluence': False, 'direction': 'both'},
    'Type A only, Longs': {'enable_type_b': False, 'confluence': False, 'direction': 'long_only'},
    'Type A only, Confluence': {'enable_type_b': False, 'confluence': True, 'direction': 'both'},
    'Type B only, Longs': {'enable_type_b': True, 'confluence': True, 'direction': 'long_only'},
    'Type B only, Shorts': {'enable_type_b': True, 'confluence': True, 'direction': 'short_only'},
    'Type A only, Longs + $80 stop': {'enable_type_b': False, 'confluence': False, 'direction': 'long_only', 'max_loss': 80.0},
}

tsla_configs = {
    'Type A only, Both': {'enable_type_b': False, 'confluence': False, 'direction': 'both'},
    'Type A only, Shorts': {'enable_type_b': False, 'confluence': False, 'direction': 'short_only'},
    'Type B only, Shorts': {'enable_type_b': True, 'confluence': True, 'direction': 'short_only'},
    'Type A only, Confluence': {'enable_type_b': False, 'confluence': True, 'direction': 'both'},
    'Type B, Shorts + $100 stop': {'enable_type_b': True, 'confluence': False, 'direction': 'short_only', 'max_loss': 100.0},
}

test_sym('NVDA', nvda_configs)
test_sym('TSLA', tsla_configs)
