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
        min_dte: int = 0,
        max_dte: int = 5
    ) -> Optional[str]:
        """
        Finds the optimal option contract for the given underlying and direction.
        Filters by option type (CALL/PUT), expiration window, and strike range near current_price.
        For 'itm': selects deep ITM delta ~0.80 (strike ~ 1-2% ITM).
        """
        from alpaca.trading.requests import GetOptionContractsRequest
        from alpaca.trading.enums import ContractType

        target_type = ContractType.CALL if direction.upper() == "LONG" else ContractType.PUT
        today = datetime.date.today()

        # Calculate strike search range and target strike (~1.5% ITM)
        if direction.upper() == "LONG":
            target_strike = current_price * 0.985
            strike_min = str(int(current_price * 0.90))
            strike_max = str(int(current_price * 1.02))
        else:
            target_strike = current_price * 1.015
            strike_min = str(int(current_price * 0.98))
            strike_max = str(int(current_price * 1.10))

        # Query Alpaca with exact type, expiration, and strike range filters
        exp_start = today + datetime.timedelta(days=min_dte)
        exp_end = today + datetime.timedelta(days=max(5, max_dte + 2))

        try:
            req = GetOptionContractsRequest(
                underlying_symbols=[underlying.upper()],
                status="active",
                type=target_type,
                expiration_date_gte=exp_start,
                expiration_date_lte=exp_end,
                strike_price_gte=strike_min,
                strike_price_lte=strike_max,
                limit=100
            )
            res = self.trading_client.get_option_contracts(req)
            candidates = res.option_contracts
        except Exception as e:
            print(f"[!] Error querying option contracts for {underlying}: {e}")
            candidates = []

        # Fallback: if narrow strike range returned nothing, broaden strike search
        if not candidates:
            try:
                req = GetOptionContractsRequest(
                    underlying_symbols=[underlying.upper()],
                    status="active",
                    type=target_type,
                    expiration_date_gte=today,
                    expiration_date_lte=today + datetime.timedelta(days=14),
                    limit=100
                )
                res = self.trading_client.get_option_contracts(req)
                candidates = res.option_contracts
            except Exception as e:
                print(f"[!] Fallback error querying contracts: {e}")
                candidates = []

        if not candidates:
            print(f"[!] No active {direction} contracts found for {underlying}")
            return None

        # Filter by DTE window
        valid = []
        for c in candidates:
            exp = c.expiration_date
            if isinstance(exp, str):
                exp = datetime.datetime.strptime(exp, "%Y-%m-%d").date()
            dte = (exp - today).days
            if dte >= 0:
                valid.append(c)

        if not valid:
            valid = candidates

        best_contract = min(valid, key=lambda c: abs(float(c.strike_price) - target_strike))
        return best_contract.symbol

    def get_order_details(self, order_id: str) -> Dict[str, Any]:
        """Fetches status and filled price for an order ID."""
        try:
            order = self.trading_client.get_order_by_id(order_id)
            filled_price = float(order.filled_avg_price) if getattr(order, "filled_avg_price", None) else None
            filled_qty = int(float(order.filled_qty)) if getattr(order, "filled_qty", None) else 0
            return {
                "order_id": str(order.id),
                "status": str(order.status),
                "filled_avg_price": filled_price,
                "filled_qty": filled_qty,
                "filled_at": str(order.filled_at) if getattr(order, "filled_at", None) else None
            }
        except Exception as e:
            return {"error": str(e), "order_id": order_id}

    def get_latest_option_price(self, contract_symbol: str) -> Optional[float]:
        """Fetches the latest mid-price for an option contract."""
        try:
            from alpaca.data.requests import OptionLatestQuoteRequest
            req = OptionLatestQuoteRequest(symbol_or_symbols=contract_symbol)
            quotes = self.option_data_client.get_option_latest_quote(req)
            if contract_symbol in quotes:
                q = quotes[contract_symbol]
                bid = float(q.bid_price) if q.bid_price else 0.0
                ask = float(q.ask_price) if q.ask_price else 0.0
                if bid > 0 and ask > 0:
                    return round((bid + ask) / 2.0, 2)
                elif ask > 0:
                    return ask
                elif bid > 0:
                    return bid
        except Exception:
            pass
        return None

    def _wait_for_fill(
        self, order_id: str, timeout: float = 8.0, poll_interval: float = 0.5
    ) -> Dict[str, Any]:
        """Poll an order until it fills, terminates, or the timeout expires.

        Returns the most recent ``get_order_details`` payload. Callers must
        check ``filled_qty`` rather than assuming a submitted order filled.
        """
        import time

        terminal_tokens = (
            "filled",
            "canceled",
            "cancelled",
            "expired",
            "rejected",
            "done_for_day",
            "replaced",
        )
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}

        while True:
            last = self.get_order_details(order_id)
            status = str(last.get("status", "")).lower()
            filled_qty = int(last.get("filled_qty") or 0)

            # Alpaca renders statuses like "OrderStatus.FILLED" or
            # "OrderStatus.PARTIALLY_FILLED", so match by substring.
            if "partially_filled" in status:
                return last
            if any(token in status for token in terminal_tokens):
                return last
            if time.monotonic() >= deadline:
                return last

            time.sleep(poll_interval)

    def _cancel_remainder(self, order_id: str):
        """Best-effort cancel of any unfilled remainder."""
        try:
            self.trading_client.cancel_order_by_id(order_id)
        except Exception:
            pass

    def buy_to_open(self, contract_symbol: str, qty: int = 2) -> Dict[str, Any]:
        """Submits a market buy order to open an option position with buying power protection."""
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce

        # Verify options buying power
        try:
            acc = self.trading_client.get_account()
            opt_bp = float(acc.options_buying_power) if getattr(acc, "options_buying_power", None) else float(acc.cash)
        except Exception:
            opt_bp = 999999.0

        est_price = self.get_latest_option_price(contract_symbol)
        if est_price and est_price > 0:
            total_cost = est_price * 100.0 * qty
            if total_cost > opt_bp:
                if (est_price * 100.0 <= opt_bp) and qty > 1:
                    print(f"[Alpaca] Adjusting qty from {qty} to 1 to fit options buying power (${opt_bp:,.2f})")
                    qty = 1
                else:
                    err_msg = f"Insufficient options buying power: Required ~${total_cost:,.2f}, Available ${opt_bp:,.2f}"
                    print(f"[Alpaca] BUY ORDER ABORTED: {err_msg}")
                    return {
                        "error": err_msg,
                        "success": False,
                        "symbol": contract_symbol,
                        "qty": qty,
                        "status": "REJECTED"
                    }

        try:
            req = MarketOrderRequest(
                symbol=contract_symbol,
                qty=qty,
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY
            )
            order = self.trading_client.submit_order(req)
            order_id = str(order.id)
            print(f"[Alpaca] BOUGHT TO OPEN {qty}x {contract_symbol} (Order ID: {order_id})")

            # Do not report success on submission alone. Poll until the order
            # actually fills; otherwise the engine would log a position it
            # does not own.
            details = self._wait_for_fill(order_id)
            filled_price = details.get("filled_avg_price")
            filled_qty = int(details.get("filled_qty") or 0)
            status = str(details.get("status", order.status))
            success = filled_qty > 0

            if filled_qty < qty:
                self._cancel_remainder(order_id)
                # Re-read once: a market order can fill between the timeout and
                # the cancel, and reporting a false failure would leave the
                # engine flat while the broker actually holds the contract.
                final = self.get_order_details(order_id)
                final_filled = int(final.get("filled_qty") or 0)
                if final_filled > filled_qty:
                    details = final
                    filled_qty = final_filled
                    filled_price = final.get("filled_avg_price") or filled_price
                    status = str(final.get("status", status))
                    success = filled_qty > 0

            if not success:
                err = details.get("error") or f"Order not filled (status={status})"
                print(f"[Alpaca] BUY ORDER NOT FILLED for {contract_symbol}: {err}")
                return {
                    "order_id": order_id,
                    "error": err,
                    "success": False,
                    "symbol": contract_symbol,
                    "qty": qty,
                    "filled_qty": filled_qty,
                    "status": status,
                }

            return {
                "order_id": order_id,
                "symbol": contract_symbol,
                "qty": qty,
                "filled_qty": filled_qty,
                "side": "BUY",
                "status": status,
                "filled_avg_price": filled_price,
                "success": True,
            }
        except Exception as e:
            print(f"[Alpaca] BUY ORDER FAILED for {contract_symbol}: {e}")
            return {
                "error": str(e),
                "success": False,
                "symbol": contract_symbol,
                "qty": qty,
                "filled_qty": 0,
                "status": "FAILED",
            }

    def sell_to_close(self, contract_symbol: str, qty: int = 1, reason: str = "TRIM") -> Dict[str, Any]:
        """Submits a market sell order to close or trim an open option position."""
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce

        try:
            req = MarketOrderRequest(
                symbol=contract_symbol,
                qty=qty,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY
            )
            order = self.trading_client.submit_order(req)
            order_id = str(order.id)
            print(f"[Alpaca] SOLD TO CLOSE ({reason}) {qty}x {contract_symbol} (Order ID: {order_id})")

            # Verify the fill. A submitted market order is not a closed
            # position; the engine relies on filled_qty to decide whether it
            # may mark the trade closed.
            details = self._wait_for_fill(order_id)
            filled_price = details.get("filled_avg_price")
            filled_qty = int(details.get("filled_qty") or 0)
            status = str(details.get("status", order.status))
            success = filled_qty > 0

            if filled_qty < qty:
                self._cancel_remainder(order_id)
                # Re-read once: a market order can fill between the timeout and
                # the cancel, and reporting a false failure would leave the
                # engine flat while the broker actually holds the contract.
                final = self.get_order_details(order_id)
                final_filled = int(final.get("filled_qty") or 0)
                if final_filled > filled_qty:
                    details = final
                    filled_qty = final_filled
                    filled_price = final.get("filled_avg_price") or filled_price
                    status = str(final.get("status", status))
                    success = filled_qty > 0

            if not success:
                err = details.get("error") or f"Order not filled (status={status})"
                print(f"[Alpaca] SELL ORDER NOT FILLED ({reason}) for {contract_symbol}: {err}")
                return {
                    "order_id": order_id,
                    "error": err,
                    "success": False,
                    "symbol": contract_symbol,
                    "qty": qty,
                    "filled_qty": filled_qty,
                    "side": "SELL",
                    "reason": reason,
                    "status": status,
                }

            return {
                "order_id": order_id,
                "symbol": contract_symbol,
                "qty": qty,
                "filled_qty": filled_qty,
                "side": "SELL",
                "reason": reason,
                "status": status,
                "filled_avg_price": filled_price,
                "success": True,
            }
        except Exception as e:
            print(f"[Alpaca] SELL ORDER NOTICE ({reason}) for {contract_symbol}: {e}")
            return {
                "error": str(e),
                "success": False,
                "symbol": contract_symbol,
                "qty": qty,
                "filled_qty": 0,
                "reason": reason,
                "status": "FAILED",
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

