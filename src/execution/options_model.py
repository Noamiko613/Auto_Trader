from enum import Enum
from dataclasses import dataclass


class FrictionScenario(Enum):
    FRICTIONLESS = "FRICTIONLESS"
    LOW = "LOW"
    MID = "MID"          # Default benchmark from report ($46.30/trade)
    HIGH = "HIGH"


@dataclass
class FrictionConfig:
    spread_cost: float       # Bid-ask round-trip ($)
    commissions: float       # Broker commissions ($)
    theta_per_hour: float    # Theta decay rate ($/hr)
    stop_slippage: float     # Slippage on stop ($)

    @property
    def total_fixed_friction(self) -> float:
        return self.spread_cost + self.commissions + self.stop_slippage


SCENARIOS = {
    FrictionScenario.FRICTIONLESS: FrictionConfig(spread_cost=0.0, commissions=0.0, theta_per_hour=0.0, stop_slippage=0.0),
    FrictionScenario.LOW: FrictionConfig(spread_cost=10.0, commissions=0.0, theta_per_hour=10.0, stop_slippage=5.0),
    FrictionScenario.MID: FrictionConfig(spread_cost=20.0, commissions=1.30, theta_per_hour=15.0, stop_slippage=10.0),
    FrictionScenario.HIGH: FrictionConfig(spread_cost=30.0, commissions=1.30, theta_per_hour=25.0, stop_slippage=15.0),
}


class OptionsFrictionModel:
    """
    Models 0DTE option payoff and friction as documented in §6 of the Automation Report.
    Converts underlying SPY/QQQ price moves into realistic net option returns.
    """
    def __init__(
        self,
        scenario: FrictionScenario = FrictionScenario.MID,
        initial_premium: float = 120.0,   # $1.20 contract ($120)
        contract_delta: float = 0.50,     # ATM delta ~0.50
        planned_risk: float = 50.0        # ~$50 planned stop loss
    ):
        self.scenario = scenario
        self.config = SCENARIOS[scenario]
        self.initial_premium = initial_premium
        self.contract_delta = contract_delta
        self.planned_risk = planned_risk

    def calculate_option_pnl(
        self,
        underlying_pnl_points: float,
        hold_time_minutes: float,
        is_winner: bool,
        contracts: int = 1
    ) -> dict:
        """
        Calculates gross option PnL, friction breakdown, and net option PnL.
        """
        # Delta move: 1 point underlying move * 100 shares * delta
        gross_pnl = underlying_pnl_points * 100.0 * self.contract_delta * contracts

        # If losing trade, max loss is typically capped around premium / planned stop
        if not is_winner and gross_pnl < -self.initial_premium * contracts:
            gross_pnl = -self.initial_premium * contracts

        # Theta decay based on holding duration (hours)
        hold_hours = max(hold_time_minutes / 60.0, 0.1)
        theta_cost = self.config.theta_per_hour * hold_hours * contracts

        # Slippage applied predominantly on stop-outs
        slippage = self.config.stop_slippage * contracts if not is_winner else (self.config.stop_slippage * 0.3 * contracts)
        spread = self.config.spread_cost * contracts
        commissions = self.config.commissions * contracts

        total_friction = spread + commissions + theta_cost + slippage
        net_pnl = gross_pnl - total_friction

        return {
            "gross_pnl": gross_pnl,
            "net_pnl": net_pnl,
            "total_friction": total_friction,
            "spread_cost": spread,
            "commissions": commissions,
            "theta_cost": theta_cost,
            "slippage": slippage,
            "r_multiple": net_pnl / (self.planned_risk * contracts) if self.planned_risk > 0 else 0.0
        }
