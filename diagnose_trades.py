"""Deep diagnostic: break down every trade for each symbol to find optimization levers."""
import pandas as pd
import backtrader as bt
from src.strategy.premarket_retest import PremarketRetestStrategy
from src.data_feed import PremarketDataFeed
from src.data_feed.databento_feed import process_intraday_dataframe

# Full config: include ALL 6 symbols with best-known settings
config = {
    'QQQ':  {'enable_type_b': False, 'confluence': False},
    'SPY':  {'enable_type_b': True,  'confluence': True},
    'NVDA': {'enable_type_b': True,  'confluence': False},
    'AAPL': {'enable_type_b': False, 'confluence': False},
    'TSLA': {'enable_type_b': True,  'confluence': False},
    'AMD':  {'enable_type_b': True,  'confluence': False},
}

print("\n" + "="*100)
print("DEEP TRADE DIAGNOSTIC — ALL 6 ASSETS (DATABENTO 60-DAY)")
print("="*100)

grand_trades = []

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
        contract_mode='itm',
        contracts=2
    )
    strats = cerebro.run()
    st = strats[0]
    tdf = pd.DataFrame(st.trade_records)

    if len(tdf) == 0:
        print(f"\n--- {sym}: NO TRADES ---")
        continue

    tdf['symbol'] = sym
    grand_trades.append(tdf)

    # Per-symbol breakdown
    wins = tdf[tdf['option_net_pnl'] > 0]
    losses = tdf[tdf['option_net_pnl'] <= 0]
    avg_win = wins['option_net_pnl'].mean() if len(wins) > 0 else 0
    avg_loss = losses['option_net_pnl'].mean() if len(losses) > 0 else 0
    max_win = wins['option_net_pnl'].max() if len(wins) > 0 else 0
    max_loss = losses['option_net_pnl'].min() if len(losses) > 0 else 0
    avg_hold = tdf['hold_minutes'].mean()
    t1_rate = tdf['t1_hit'].sum() / len(tdf) * 100

    print(f"\n{'='*80}")
    print(f"  {sym}: {len(tdf)} trades | WR: {len(wins)/len(tdf)*100:.1f}% | Net: ${tdf['option_net_pnl'].sum():.2f}")
    print(f"  Avg Win: ${avg_win:.2f} | Avg Loss: ${avg_loss:.2f} | Max Win: ${max_win:.2f} | Max Loss: ${max_loss:.2f}")
    print(f"  Avg Hold: {avg_hold:.1f}min | T1 Hit Rate: {t1_rate:.0f}%")
    print(f"{'='*80}")

    # Exit reason breakdown
    print(f"  Exit Reasons:")
    for reason, group in tdf.groupby('exit_reason'):
        cnt = len(group)
        pnl = group['option_net_pnl'].sum()
        wr = (group['option_net_pnl'] > 0).mean() * 100
        print(f"    {reason:25s}: {cnt:>2} trades | WR: {wr:>5.1f}% | Net: ${pnl:>9.2f}")

    # Setup type breakdown
    print(f"  Setup Types:")
    for stype, group in tdf.groupby('setup_type'):
        cnt = len(group)
        pnl = group['option_net_pnl'].sum()
        wr = (group['option_net_pnl'] > 0).mean() * 100
        print(f"    {stype:25s}: {cnt:>2} trades | WR: {wr:>5.1f}% | Net: ${pnl:>9.2f}")

    # Direction breakdown
    print(f"  Direction:")
    for d, group in tdf.groupby('direction'):
        cnt = len(group)
        pnl = group['option_net_pnl'].sum()
        wr = (group['option_net_pnl'] > 0).mean() * 100
        print(f"    {d:25s}: {cnt:>2} trades | WR: {wr:>5.1f}% | Net: ${pnl:>9.2f}")

    # Print individual losing trades
    if len(losses) > 0:
        print(f"  Largest Losers:")
        worst = losses.nsmallest(3, 'option_net_pnl')
        for _, row in worst.iterrows():
            print(f"    {row['date']} | {row['direction']:5s} | {row['setup_type']:15s} | "
                  f"Entry: {row['entry_price']:.2f} Exit: {row['exit_price']:.2f} | "
                  f"Hold: {row['hold_minutes']:.0f}min | Reason: {row['exit_reason']:20s} | PnL: ${row['option_net_pnl']:.2f}")

# Grand summary
if grand_trades:
    all_df = pd.concat(grand_trades, ignore_index=True)
    total = len(all_df)
    total_wins = (all_df['option_net_pnl'] > 0).sum()
    total_pnl = all_df['option_net_pnl'].sum()

    print(f"\n{'='*100}")
    print(f"GRAND TOTAL: {total} trades | WR: {total_wins/total*100:.1f}% | Net PnL: ${total_pnl:.2f}")
    print(f"Avg Win: ${all_df[all_df['option_net_pnl']>0]['option_net_pnl'].mean():.2f} | "
          f"Avg Loss: ${all_df[all_df['option_net_pnl']<=0]['option_net_pnl'].mean():.2f}")
    print(f"{'='*100}")

    # Which symbols should stay / go?
    print(f"\n--- SYMBOL PROFITABILITY RANKING ---")
    sym_summary = all_df.groupby('symbol').agg(
        trades=('option_net_pnl', 'count'),
        net_pnl=('option_net_pnl', 'sum'),
        avg_pnl=('option_net_pnl', 'mean'),
        win_rate=('option_net_pnl', lambda x: (x > 0).mean() * 100),
    ).sort_values('net_pnl', ascending=False)
    print(sym_summary.to_string())
