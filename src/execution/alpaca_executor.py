"""Alpaca Options Execution Engine for paper and live trading."""
import os
import datetime
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv

load_dotenv()


class AlpacaOptionsExecutor:
    """
    Executes option orders against Alpaca Trading API.
    Handles option contract discovery (Deep ITM or ATM), order routing,
    position tracking, and bracket/trim exits.
    """
    def __init__(self, paper: bool = True):
        self.paper = paper
        self.api_key = os.getenv("ALPACA_API_KEY", "")
        self.secret_key = os.getenv("ALPACA_SECRET_KEY", "")

        if not self.api_key or not self.secret_key:
            raise ValueError(
                "ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env to use AlpacaOptionsExecutor."
            )

        from alpaca.trading.client import TradingClient
        from alpaca.data.historical.stock import StockHistoricalDataClient
        from alpaca.data.historical.option import OptionHistoricalDataClient

        self.trading_client = TradingClient(self.api_key, self.secret_key, paper=self.paper)
        self.stock_data_client = StockHistoricalDataClient(self.api_key, self.secret_key)
        self.option_data_client = OptionHistoricalDataClient(self.api_key, self.secret_key)

    def get_account_summary(self) -> Dict[str, Any]:
        """Returns account cash, portfolio value, buying power, and status."""
        acc = self.trading_client.get_account()
        return {
            "account_number": acc.account_number,
            "status": str(acc.status),
            "cash": float(acc.cash) if acc.cash else 0.0,
            "portfolio_value": float(acc.portfolio_value) if acc.portfolio_value else 0.0,
            "buying_power": float(acc.buying_power) if acc.buying_power else 0.0,
            "pattern_day_trader": getattr(acc, "pattern_day_trader", False)
        }

    def get_market_clock(self) -> Dict[str, Any]:
        """Returns whether market is open, current time, and next open/close."""
        clock = self.trading_client.get_clock()
        return {
            "is_open": clock.is_open,
            "timestamp": clock.timestamp,
            "next_open": clock.next_open,
            "next_close": clock.next_close
        }

    def find_best_option_contract(
        self,
        underlying: str,
        direction: str,
        current_price: float,
        contract_mode: str = "itm",
        min_dte: int = 1,
        max_dte: int = 3
    ) -> Optional[str]:
        """
        Finds the optimal option contract for the given underlying and direction.
        For 'itm': selects deep ITM delta ~0.80 (strike ~ 1-2% ITM).
        For '1dte' or '0dte': selects near-the-money strike expiring closest.
        """
        from alpaca.trading.requests import GetOptionContractsRequest
        from alpaca.trading.enums import ContractType

        target_type = ContractType.CALL if direction.upper() == "LONG" else ContractType.PUT

        req = GetOptionContractsRequest(
            underlying_symbols=[underlying.upper()],
            status="active",
            limit=100
        )
        res = self.trading_client.get_option_contracts(req)
        contracts = [c for c in res.option_contracts if c.type == target_type]

        if not contracts:
            print(f"[!] No active {direction} contracts found for {underlying}")
            return None

        # Filter by expiration date
        today = datetime.date.today()
        valid_contracts = []
        for c in contracts:
            exp = c.expiration_date
            if isinstance(exp, str):
                exp = datetime.datetime.strptime(exp, "%Y-%m-%d").date()
            dte = (exp - today).days
            if min_dte <= dte <= max_dte or (dte >= 0 and not valid_contracts):
                valid_contracts.append((c, dte))

        if not valid_contracts:
            valid_contracts = [(c, (c.expiration_date - today).days if isinstance(c.expiration_date, datetime.date) else 1) for c in contracts]

        # Target strike selection
        # For Call (LONG): ITM strike is BELOW current_price
        # For Put (SHORT): ITM strike is ABOVE current_price
        if contract_mode.lower() == "itm":
            if direction.upper() == "LONG":
                target_strike = current_price * 0.985  # ~1.5% ITM
                # Find strike closest to target_strike but <= current_price
                candidates = [c for c, dte in valid_contracts if float(c.strike_price) <= current_price]
            else:
                target_strike = current_price * 1.015  # ~1.5% ITM
                # Find strike closest to target_strike but >= current_price
                candidates = [c for c, dte in valid_contracts if float(c.strike_price) >= current_price]
        else:
            # ATM
            target_strike = current_price
            candidates = [c for c, dte in valid_contracts]

        if not candidates:
            candidates = [c for c, dte in valid_contracts]

        best_contract = min(candidates, key=lambda c: abs(float(c.strike_price) - target_strike))
        return best_contract.symbol

    def buy_to_open(self, contract_symbol: str, qty: int = 2) -> Dict[str, Any]:
        """Submits a market buy order to open an option position."""
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce

        req = MarketOrderRequest(
            symbol=contract_symbol,
            qty=qty,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.DAY
        )
        order = self.trading_client.submit_order(req)
        print(f"[Alpaca] BOUGHT TO OPEN {qty}x {contract_symbol} (Order ID: {order.id})")
        return {
            "order_id": str(order.id),
            "symbol": contract_symbol,
            "qty": qty,
            "side": "BUY",
            "status": str(order.status)
        }

    def sell_to_close(self, contract_symbol: str, qty: int = 1, reason: str = "TRIM") -> Dict[str, Any]:
        """Submits a market sell order to close or trim an open option position."""
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce

        req = MarketOrderRequest(
            symbol=contract_symbol,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY
        )
        order = self.trading_client.submit_order(req)
        print(f"[Alpaca] SOLD TO CLOSE ({reason}) {qty}x {contract_symbol} (Order ID: {order.id})")
        return {
            "order_id": str(order.id),
            "symbol": contract_symbol,
            "qty": qty,
            "side": "SELL",
            "reason": reason,
            "status": str(order.status)
        }

    def get_open_positions(self) -> List[Dict[str, Any]]:
        """Retrieves all open positions from Alpaca."""
        positions = self.trading_client.get_all_positions()
        res = []
        for p in positions:
            res.append({
                "symbol": p.symbol,
                "qty": int(p.qty),
                "avg_entry_price": float(p.avg_entry_price),
                "current_price": float(p.current_price) if p.current_price else 0.0,
                "market_value": float(p.market_value) if p.market_value else 0.0,
                "unrealized_pl": float(p.unrealized_pl) if p.unrealized_pl else 0.0,
                "unrealized_plpc": float(p.unrealized_plpc) if p.unrealized_plpc else 0.0
            })
        return res
