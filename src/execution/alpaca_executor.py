"""Alpaca Options Execution Engine for paper and live trading."""
import os
import datetime
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv

load_dotenv()


class AlpacaOptionsExecutor:
    """
    Executes option orders against Alpaca Trading API.
    Handles option contract discovery (Deep ITM or ATM), quote/spread
    filtering, limit-order routing, position tracking, and trim exits.
    """
    def __init__(
        self,
        paper: bool = True,
        max_option_spread: float = 0.15,
        max_option_spread_pct: float = 0.0075,
        min_option_open_interest: int = 100,
    ):
        self.paper = paper
        self.api_key = os.getenv("ALPACA_API_KEY", "")
        self.secret_key = os.getenv("ALPACA_SECRET_KEY", "")
        self.max_option_spread = float(max_option_spread)
        self.max_option_spread_pct = float(max_option_spread_pct)
        self.min_option_open_interest = int(min_option_open_interest)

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
            "options_buying_power": float(getattr(acc, "options_buying_power", 0) or 0.0),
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

    # ─── Contract discovery ───

    @staticmethod
    def _as_date(value) -> datetime.date:
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        return datetime.date.fromisoformat(str(value)[:10])

    @staticmethod
    def _next_trading_day(day: datetime.date) -> datetime.date:
        nxt = day + datetime.timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += datetime.timedelta(days=1)
        return nxt

    def get_option_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, float]]:
        """Return bid/ask/mid/spread for one or more option contracts."""
        if not symbols:
            return {}
        try:
            from alpaca.data.requests import OptionLatestQuoteRequest

            req = OptionLatestQuoteRequest(symbol_or_symbols=list(symbols))
            raw = self.option_data_client.get_option_latest_quote(req)
        except Exception as e:
            print(f"[Alpaca] Quote request failed: {e}")
            return {}

        out: Dict[str, Dict[str, float]] = {}
        for symbol, quote in (raw or {}).items():
            bid = float(quote.bid_price) if getattr(quote, "bid_price", None) else 0.0
            ask = float(quote.ask_price) if getattr(quote, "ask_price", None) else 0.0
            mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else (ask or bid)
            spread = max(0.0, ask - bid) if bid > 0 and ask > 0 else 0.0
            spread_pct = (spread / mid) if mid > 0 else 0.0
            out[symbol] = {
                "bid": bid,
                "ask": ask,
                "mid": round(mid, 2) if mid else 0.0,
                "spread": round(spread, 2),
                "spread_pct": spread_pct,
                "bid_size": float(getattr(quote, "bid_size", 0) or 0),
                "ask_size": float(getattr(quote, "ask_size", 0) or 0),
            }
        return out

    def get_option_quote(self, symbol: str) -> Optional[Dict[str, float]]:
        return self.get_option_quotes([symbol]).get(symbol)

    def find_best_option_contract(
        self,
        underlying: str,
        direction: str,
        current_price: float,
        contract_mode: str = "itm",
        min_dte: int = 0,
        max_dte: int = 5,
    ) -> Optional[str]:
        """Find a liquid option contract that matches the configured mode.

        Modes:
          * ``0dte``  — today's expiry, ATM strike.
          * ``1dte``  — next trading day's expiry, ATM strike.
          * ``itm``   — 1-2 DTE, ~1.5% in-the-money (delta ~0.80).
          * ``stock`` — options-only executor proxy: 1 DTE ATM. The live path
            logs this explicitly so it is never mistaken for share execution.

        Candidates are ranked by expiry, quote spread and strike distance. A
        contract whose spread exceeds the configured cap is not returned; the
        engine then skips the trade instead of paying an unbounded spread.
        """
        from alpaca.trading.requests import GetOptionContractsRequest
        from alpaca.trading.enums import ContractType

        is_long = direction.upper() == "LONG"
        target_type = ContractType.CALL if is_long else ContractType.PUT
        today = datetime.date.today()
        mode = (contract_mode or "itm").lower()

        if mode == "0dte":
            expiries = [today]
            strike_offset = 0.0
        elif mode == "1dte":
            expiries = [self._next_trading_day(today)]
            strike_offset = 0.0
        elif mode == "stock":
            expiries = [self._next_trading_day(today)]
            strike_offset = 0.0
            print(
                "[Alpaca] NOTE: contract_mode='stock' maps to 1DTE ATM options "
                "in this options-only executor."
            )
        else:
            first = self._next_trading_day(today)
            expiries = [first, self._next_trading_day(first)]
            strike_offset = 0.015

        if is_long:
            target_strike = current_price * (1.0 - strike_offset)
            strike_min = str(int(current_price * 0.90))
            strike_max = str(int(current_price * 1.02))
        else:
            target_strike = current_price * (1.0 + strike_offset)
            strike_min = str(int(current_price * 0.98))
            strike_max = str(int(current_price * 1.10))

        expiry_candidates: List[tuple] = []
        for expiry_index, expiry in enumerate(expiries):
            try:
                req = GetOptionContractsRequest(
                    underlying_symbols=[underlying.upper()],
                    status="active",
                    type=target_type,
                    expiration_date=expiry,
                    strike_price_gte=strike_min,
                    strike_price_lte=strike_max,
                    limit=100,
                )
                res = self.trading_client.get_option_contracts(req)
                contracts = list(res.option_contracts or [])
            except Exception as e:
                print(f"[Alpaca] Contract query failed for {underlying} {expiry}: {e}")
                contracts = []

            if not contracts:
                continue

            valid = []
            for contract in contracts:
                if not getattr(contract, "tradable", True):
                    continue
                if self._as_date(contract.expiration_date) != expiry:
                    continue
                oi = getattr(contract, "open_interest", None)
                if (
                    self.min_option_open_interest > 0
                    and oi is not None
                    and int(oi) > 0
                    and int(oi) < self.min_option_open_interest
                ):
                    continue
                valid.append(contract)

            valid.sort(
                key=lambda c: abs(float(c.strike_price) - target_strike)
            )
            expiry_candidates.extend((expiry_index, c) for c in valid[:8])

        if not expiry_candidates:
            print(f"[!] No active {direction} contracts found for {underlying}")
            return None

        quotes = self.get_option_quotes([c.symbol for _, c in expiry_candidates])
        scored = []
        for expiry_index, contract in expiry_candidates:
            quote = quotes.get(contract.symbol)
            if not quote or quote["bid"] <= 0 or quote["ask"] <= 0:
                continue
            if quote["spread"] > self.max_option_spread:
                continue
            if quote["spread_pct"] > self.max_option_spread_pct:
                continue
            strike_dist = abs(float(contract.strike_price) - target_strike)
            scored.append(
                (
                    expiry_index,
                    round(quote["spread_pct"], 6),
                    strike_dist,
                    contract.symbol,
                    quote,
                )
            )

        if not scored:
            # If quotes were unavailable for every candidate, fall back to the
            # nearest strike so a transient quote outage does not silently
            # disable the strategy. If quotes existed but were all too wide,
            # skip the trade: that is the cost protection working.
            if not quotes:
                expiry_index, fallback = min(
                    expiry_candidates,
                    key=lambda item: (
                        item[0],
                        abs(float(item[1].strike_price) - target_strike),
                    ),
                )
                print(
                    f"[!] Quote unavailable for {underlying}; using nearest "
                    f"contract {fallback.symbol} without a spread check."
                )
                return fallback.symbol
            print(
                f"[!] No {underlying} {direction} contract passed the spread "
                f"filter (max ${self.max_option_spread:.2f} / "
                f"{self.max_option_spread_pct * 100:.1f}%)."
            )
            return None

        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        best = scored[0]
        print(
            f"[Alpaca] Selected {best[3]} | spread ${best[4]['spread']:.2f} "
            f"({best[4]['spread_pct'] * 100:.1f}%) | mid ${best[4]['mid']:.2f}"
        )
        return best[3]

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
        quote = self.get_option_quote(contract_symbol)
        if quote:
            if quote["mid"] > 0:
                return quote["mid"]
            if quote["ask"] > 0:
                return quote["ask"]
            if quote["bid"] > 0:
                return quote["bid"]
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

    def _finalize_order(
        self, order_id: str, requested_qty: int, initial_status: str
    ) -> Dict[str, Any]:
        """Poll, cancel any remainder, re-read once, and report the real fill."""
        details = self._wait_for_fill(order_id)
        filled_price = details.get("filled_avg_price")
        filled_qty = int(details.get("filled_qty") or 0)
        status = str(details.get("status", initial_status))
        success = filled_qty > 0

        if filled_qty < requested_qty:
            self._cancel_remainder(order_id)
            # Re-read once: an order can fill between the timeout and the
            # cancel, and reporting a false failure would leave the engine
            # flat while the broker actually holds the contract.
            final = self.get_order_details(order_id)
            final_filled = int(final.get("filled_qty") or 0)
            if final_filled > filled_qty:
                details = final
                filled_qty = final_filled
                filled_price = final.get("filled_avg_price") or filled_price
                status = str(final.get("status", status))
                success = filled_qty > 0

        return {
            "order_id": order_id,
            "filled_qty": filled_qty,
            "filled_avg_price": filled_price,
            "status": status,
            "success": success,
            "error": details.get("error"),
        }

    def _submit_order(
        self,
        contract_symbol: str,
        qty: int,
        side: str,
        reason: str,
        limit_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Submit a limit order (preferred) or a market fallback, then verify."""
        from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce

        side_upper = side.upper()
        side_enum = OrderSide.BUY if side_upper == "BUY" else OrderSide.SELL
        order_type = "LIMIT" if limit_price and limit_price > 0 else "MARKET"

        try:
            if order_type == "LIMIT":
                req = LimitOrderRequest(
                    symbol=contract_symbol,
                    qty=qty,
                    side=side_enum,
                    time_in_force=TimeInForce.DAY,
                    limit_price=round(float(limit_price), 2),
                )
            else:
                req = MarketOrderRequest(
                    symbol=contract_symbol,
                    qty=qty,
                    side=side_enum,
                    time_in_force=TimeInForce.DAY,
                )
            order = self.trading_client.submit_order(req)
            order_id = str(order.id)
            price_text = (
                f" @ limit ${limit_price:.2f}" if order_type == "LIMIT" else " at market"
            )
            print(
                f"[Alpaca] {side_upper} {order_type} {reason} {qty}x "
                f"{contract_symbol}{price_text} (Order ID: {order_id})"
            )

            result = self._finalize_order(order_id, qty, str(order.status))
            result.update(
                {
                    "symbol": contract_symbol,
                    "qty": qty,
                    "side": side_upper,
                    "reason": reason,
                    "order_type": order_type,
                    "limit_price": limit_price,
                }
            )
            if result["success"]:
                print(
                    f"[Alpaca] {side_upper} FILLED {result['filled_qty']}x "
                    f"{contract_symbol} @ ${result['filled_avg_price']}"
                )
            else:
                print(
                    f"[Alpaca] {side_upper} NOT FILLED ({reason}) for "
                    f"{contract_symbol}: "
                    f"{result.get('error') or result.get('status')}"
                )
            return result
        except Exception as e:
            print(f"[Alpaca] {side_upper} ORDER FAILED ({reason}) for {contract_symbol}: {e}")
            return {
                "error": str(e),
                "success": False,
                "symbol": contract_symbol,
                "qty": qty,
                "filled_qty": 0,
                "side": side_upper,
                "reason": reason,
                "order_type": order_type,
                "limit_price": limit_price,
                "status": "FAILED",
            }

    def buy_to_open(
        self,
        contract_symbol: str,
        qty: int = 2,
        limit_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Open a long option position with a limit order at the ask/mid.

        A limit at the ask is marketable but caps the price at the displayed
        ask. If it does not fill, one retry at ask + $0.02 is attempted before
        giving up. Market orders are used only when no quote is available.
        """
        quote = self.get_option_quote(contract_symbol)
        est_price = (
            limit_price
            or (quote.get("ask") if quote else None)
            or (quote.get("mid") if quote else None)
            or self.get_latest_option_price(contract_symbol)
        )

        # Verify options buying power against the actual quoted cost.
        try:
            acc = self.trading_client.get_account()
            opt_bp = (
                float(acc.options_buying_power)
                if getattr(acc, "options_buying_power", None)
                else float(acc.cash)
            )
        except Exception:
            opt_bp = 999999.0

        if est_price and est_price > 0:
            total_cost = est_price * 100.0 * qty
            if total_cost > opt_bp:
                if (est_price * 100.0 <= opt_bp) and qty > 1:
                    print(
                        f"[Alpaca] Adjusting qty from {qty} to 1 to fit options "
                        f"buying power (${opt_bp:,.2f})"
                    )
                    qty = 1
                else:
                    err_msg = (
                        f"Insufficient options buying power: Required "
                        f"~${total_cost:,.2f}, Available ${opt_bp:,.2f}"
                    )
                    print(f"[Alpaca] BUY ORDER ABORTED: {err_msg}")
                    return {
                        "error": err_msg,
                        "success": False,
                        "symbol": contract_symbol,
                        "qty": qty,
                        "filled_qty": 0,
                        "side": "BUY",
                        "status": "REJECTED",
                    }

        if quote:
            print(
                f"[Alpaca] QUOTE {contract_symbol}: bid ${quote['bid']:.2f} / "
                f"ask ${quote['ask']:.2f} (spread ${quote['spread']:.2f}, "
                f"{quote['spread_pct'] * 100:.1f}%)"
            )

        if limit_price is None:
            if quote and quote.get("ask", 0) > 0:
                limit_price = quote["ask"]
            elif quote and quote.get("mid", 0) > 0:
                limit_price = round(quote["mid"] + 0.02, 2)

        result = self._submit_order(
            contract_symbol, qty, "BUY", "OPEN", limit_price=limit_price
        )
        if result.get("success"):
            return result

        # One more aggressive attempt if a quote exists. This keeps the order
        # a limit order (no unbounded slippage) while improving fill odds.
        if limit_price and quote and quote.get("ask", 0) > 0:
            retry_price = round(quote["ask"] + 0.02, 2)
            print(f"[Alpaca] Retrying BUY at ${retry_price:.2f}...")
            return self._submit_order(
                contract_symbol, qty, "BUY", "OPEN", limit_price=retry_price
            )
        return result

    def sell_to_close(
        self, contract_symbol: str, qty: int = 1, reason: str = "TRIM"
    ) -> Dict[str, Any]:
        """Close or trim an option position with a limit order at the bid/mid."""
        quote = self.get_option_quote(contract_symbol)
        limit_price = None
        if quote and quote.get("bid", 0) > 0:
            limit_price = quote["bid"]
        elif quote and quote.get("mid", 0) > 0:
            limit_price = round(max(0.01, quote["mid"] - 0.02), 2)

        if quote:
            print(
                f"[Alpaca] QUOTE {contract_symbol}: bid ${quote['bid']:.2f} / "
                f"ask ${quote['ask']:.2f} (spread ${quote['spread']:.2f})"
            )

        result = self._submit_order(
            contract_symbol, qty, "SELL", reason, limit_price=limit_price
        )
        if result.get("success"):
            return result

        if limit_price and quote and quote.get("bid", 0) > 0:
            retry_price = round(max(0.01, quote["bid"] - 0.02), 2)
            print(f"[Alpaca] Retrying SELL at ${retry_price:.2f}...")
            return self._submit_order(
                contract_symbol, qty, "SELL", reason, limit_price=retry_price
            )
        return result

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

