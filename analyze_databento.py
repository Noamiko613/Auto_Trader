import glob
import pandas as pd
import backtrader as bt
from src.strategy.premarket_retest import PremarketRetestStrategy
from src.data_feed import PremarketDataFeed
from src.data_feed.databento_feed import process_intraday_dataframe

def analyze():
    files = sorted(glob.glob('data/databento/*_60d_1m.csv'))
    results = []

    print("\n" + "="*70)
    print("DATABENTO 60-DAY SETUP-BY-SETUP ANALYSIS")
    print("="*70)

    for f in files:
        sym = f.split('\\')[-1].split('_')[0]
        df = pd.read_csv(f, parse_dates=True, index_col=0)
        processed = process_intraday_dataframe(df, symbol=sym)

        cerebro = bt.Cerebro()
        data0 = PremarketDataFeed(dataname=processed, name=f'{sym}_1m')
        cerebro.adddata(data0)
        cerebro.resampledata(data0, timeframe=bt.TimeFrame.Minutes, compression=5, name=f'{sym}_5m')
        cerebro.addstrategy(
            PremarketRetestStrategy,
            enable_type_b=True,
            require_confluence_for_type_a=False,
            contract_mode='itm',
            contracts=2
        )
        strats = cerebro.run()
        st = strats[0]
        tdf = pd.DataFrame(st.trade_records)

        if len(tdf) > 0:
            for stype, group in tdf.groupby('setup_type'):
                cnt = len(group)
                wins = len(group[group['option_net_pnl'] > 0])
                wr = (wins / cnt) * 100.0
                pnl = group['option_net_pnl'].sum()
                w_d = group[group['option_net_pnl'] > 0]['option_net_pnl'].sum()
                l_d = abs(group[group['option_net_pnl'] < 0]['option_net_pnl'].sum())
                pf = (w_d / l_d) if l_d > 0 else (999.0 if w_d > 0 else 0.0)
                results.append({
                    'Symbol': sym,
                    'Setup': stype,
                    'Trades': cnt,
                    'WR': round(wr, 1),
                    'Net_PnL': round(pnl, 2),
                    'PF': round(pf, 2)
                })

    rdf = pd.DataFrame(results)
    print(rdf.to_string(index=False))

    print("\n" + "="*70)
    print("AGGREGATE BY SETUP TYPE ACROSS ALL ASSETS:")
    print("="*70)
    agg = rdf.groupby('Setup').agg({
        'Trades': 'sum',
        'Net_PnL': 'sum'
    })
    print(agg)

if __name__ == '__main__':
    analyze()
