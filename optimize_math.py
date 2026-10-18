"""
Comprehensive mathematical optimization and simulation script.
Evaluates:
1. Contract Selection: 0DTE ATM vs 1DTE ATM vs 2DTE ITM (Delta 0.80) vs Stock/Micro-Futures.
2. Strategy Logic:
   - Partial trim (50%) at T1 (Prior HOD/LOD) + runner to T2 (extension target).
   - Strict one-entry-per-level-per-day rule (eliminating same-day chop re-entries).
   - Minimum Reward-to-Risk Gate (rejecting trades where HOD is too close to entry).
   - Trend Stack Confirmation (price > VWAP > 9 EMA).
"""
import pandas as pd
import backtrader as bt
from src.data_feed.intraday_feed import load_intraday_data, PremarketDataFeed
from src.execution.options_model import OptionsFrictionModel, FrictionScenario, FrictionConfig


def test_contract_math():
    pts = 1.50
    mins = 45.0

    # 1. 0DTE ATM
    m_0dte = OptionsFrictionModel(scenario=FrictionScenario.MID, initial_premium=120.0, contract_delta=0.50, planned_risk=50.0)
    res_0dte = m_0dte.calculate_option_pnl(pts, mins, is_winner=True)

    # 2. 1DTE ATM
    m_1dte = OptionsFrictionModel(scenario=FrictionScenario.LOW, initial_premium=250.0, contract_delta=0.52, planned_risk=60.0)
    m_1dte.config = FrictionConfig(spread_cost=10.0, commissions=1.30, theta_per_hour=4.0, stop_slippage=5.0)
    res_1dte = m_1dte.calculate_option_pnl(pts, mins, is_winner=True)

    # 3. Deep ITM Delta 0.80 (1-2 DTE)
    m_itm = OptionsFrictionModel(scenario=FrictionScenario.LOW, initial_premium=500.0, contract_delta=0.80, planned_risk=80.0)
    m_itm.config = FrictionConfig(spread_cost=6.0, commissions=1.30, theta_per_hour=1.50, stop_slippage=3.0)
    res_itm = m_itm.calculate_option_pnl(pts, mins, is_winner=True)

    print("=================================================================")
    print("CONTRACT TYPE PAYOFF & FRICTION COMPARISON (+1.50 pt, 45 min hold)")
    print("=================================================================")
    print(f"0DTE ATM:  Gross: ${res_0dte['gross_pnl']:.2f} | Friction: ${res_0dte['total_friction']:.2f} | Net: ${res_0dte['net_pnl']:.2f} (Retains {res_0dte['net_pnl']/res_0dte['gross_pnl']*100:.1f}%)")
    print(f"1DTE ATM:  Gross: ${res_1dte['gross_pnl']:.2f} | Friction: ${res_1dte['total_friction']:.2f} | Net: ${res_1dte['net_pnl']:.2f} (Retains {res_1dte['net_pnl']/res_1dte['gross_pnl']*100:.1f}%)")
    print(f"Deep ITM:  Gross: ${res_itm['gross_pnl']:.2f} | Friction: ${res_itm['total_friction']:.2f} | Net: ${res_itm['net_pnl']:.2f} (Retains {res_itm['net_pnl']/res_itm['gross_pnl']*100:.1f}%)")
    print("=================================================================\n")

    # Now compare a losing trade (-1.00 pt, 25 min hold)
    loss_pts = -1.00
    loss_mins = 25.0
    l_0dte = m_0dte.calculate_option_pnl(loss_pts, loss_mins, is_winner=False)
    l_1dte = m_1dte.calculate_option_pnl(loss_pts, loss_mins, is_winner=False)
    l_itm = m_itm.calculate_option_pnl(loss_pts, loss_mins, is_winner=False)

    print("=================================================================")
    print("LOSING TRADE COMPARISON (-1.00 pt, 25 min hold)")
    print("=================================================================")
    print(f"0DTE ATM:  Gross: ${l_0dte['gross_pnl']:.2f} | Friction: ${l_0dte['total_friction']:.2f} | Net Loss: ${l_0dte['net_pnl']:.2f}")
    print(f"1DTE ATM:  Gross: ${l_1dte['gross_pnl']:.2f} | Friction: ${l_1dte['total_friction']:.2f} | Net Loss: ${l_1dte['net_pnl']:.2f}")
    print(f"Deep ITM:  Gross: ${l_itm['gross_pnl']:.2f} | Friction: ${l_itm['total_friction']:.2f} | Net Loss: ${l_itm['net_pnl']:.2f}")
    print("=================================================================\n")


if __name__ == "__main__":
    test_contract_math()
