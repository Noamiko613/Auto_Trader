"""Quick status checker for Alpaca Paper Account and running trader."""
import os
import sys
from dotenv import load_dotenv

load_dotenv()

from src.execution.alpaca_executor import AlpacaOptionsExecutor

try:
    executor = AlpacaOptionsExecutor(paper=True)
    acc = executor.get_account_summary()
    clock = executor.get_market_clock()
    positions = executor.get_open_positions()

    print("\n" + "=" * 65)
    print("          📊 AUTO_TRADER ACCOUNT & MARKET STATUS")
    print("=" * 65)
    print(f"Account:         {acc['account_number']} ({acc['status']})")
    print(f"Cash:            ${acc['cash']:,.2f}")
    print(f"Portfolio Value: ${acc['portfolio_value']:,.2f}")
    print(f"Buying Power:    ${acc['buying_power']:,.2f}")
    print(f"Market Open:     {'YES 🟢' if clock['is_open'] else 'NO 🔴 (Closed)'}")
    print(f"Next Open:       {clock['next_open']}")
    print(f"Next Close:      {clock['next_close']}")
    print("-" * 65)
    print(f"Open Positions:  {len(positions)}")
    if positions:
        for p in positions:
            pnl_str = f"+${p['unrealized_pl']:.2f}" if p['unrealized_pl'] >= 0 else f"-${abs(p['unrealized_pl']):.2f}"
            print(f"  • {p['symbol']} | Qty: {p['qty']} | Avg: ${p['avg_entry_price']:.2f} | PnL: {pnl_str} ({p['unrealized_plpc']*100:.1f}%)")
    else:
        print("  (No positions currently open)")
    print("=" * 65 + "\n")

    # Check if trader log exists
    log_path = "logs/live_trader.log"
    if os.path.exists(log_path):
        print("Recent Trader Activity (last 5 lines):")
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
            for line in lines[-5:]:
                print("  " + line.strip())
        print()

except Exception as e:
    print(f"[!] Error fetching status: {e}")
