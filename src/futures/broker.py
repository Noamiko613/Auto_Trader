"""Broker interface, the Webull OpenAPI implementation, and a paper broker.

Webull facts this module relies on (official SDK ``webull-openapi-python-sdk``
>= 3.1, read from its source):

* Market data (``DataClient.futures_market_data``):
  ``get_futures_history_bars(symbols, category, timespan, count, real_time_required,
  start_time, end_time)`` -- 1m bars, max 1200 per call, 180 days back;
  ``get_futures_depth(symbol, category, depth)`` -- order book, up to 50 levels;
  ``get_futures_tick(symbol, category, count)`` -- trades with aggressor side.
* Instruments: ``DataClient.instrument.get_futures_instrument_by_code(code, category,
  contract_type)``.
* Orders (``TradeClient.order_v3``): ``place_order(account_id, [order])`` with
  ``instrument_type="FUTURES"``; types MARKET / LIMIT / STOP_LOSS /
  STOP_LOSS_LIMIT / TRAILING_STOP_LOSS. Combo orders (OCO/OTO/bracket) are
  **not** supported for futures, so the stop is a separate order that the
  engine cancels itself.
* Futures market data needs a paid OpenAPI subscription ("CME Non-Display",
  $228/month in Dec 2026). The default setup avoids it: signals come from
  QQQ 1m bars (``market_data.get_batch_history_bar``), covered by the free
  "Nasdaq Basic Non-Display" OpenAPI permission, and MNQ is traded with
  MARKET orders, which need no data subscription.

Response field names were taken from Webull's own MCP formatters and are
parsed defensively. Run ``python run_futures_trader.py --probe`` once to see
the raw payloads for your account before trading.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Protocol
from zoneinfo import ZoneInfo

from .noise_area import Bar
from .orderbook import BookSnapshot

ET = ZoneInfo("America/New_York")
log = logging.getLogger("futures.broker")


@dataclass(frozen=True)
class OrderState:
    client_id: str
    status: str            # SUBMITTED | PARTIAL_FILLED | FILLED | CANCELLED | FAILED | UNKNOWN
    filled_qty: int
    avg_price: Optional[float]

    @property
    def done(self) -> bool:
        return self.status in ("FILLED", "CANCELLED", "FAILED")


class Broker(Protocol):
    def bars(self, symbol: str, start: dt.datetime, end: dt.datetime) -> list[Bar]: ...
    def book(self, symbol: str, depth: int = 10) -> BookSnapshot: ...
    def position(self, symbol: str) -> tuple[int, Optional[float]]: ...
    def equity(self) -> float: ...
    def place(self, symbol: str, side: int, qty: int, order_type: str,
              limit_price: Optional[float] = None, stop_price: Optional[float] = None,
              tag: str = "") -> str: ...
    def cancel(self, client_id: str) -> None: ...
    def order(self, client_id: str) -> OrderState: ...


def new_client_id(tag: str) -> str:
    return f"na{tag[:6]}{uuid.uuid4().hex[:20]}"


# --------------------------------------------------------------------------- parsing
def _f(x: Any) -> Optional[float]:
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def parse_time(x: Any) -> dt.datetime:
    """Webull timestamps: epoch ms/s (int or digit string) or ISO-8601. Returns naive ET."""
    if isinstance(x, (int, float)) or (isinstance(x, str) and x.strip().isdigit()):
        v = float(x)
        if v > 1e11:
            v /= 1000.0
        return dt.datetime.fromtimestamp(v, tz=ET).replace(tzinfo=None)
    t = dt.datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    if t.tzinfo is not None:
        t = t.astimezone(ET).replace(tzinfo=None)
    return t


def parse_bars(payload: Any, bar_time_is_end: bool = False) -> list[Bar]:
    """Accepts ``{result:[{symbol, result:[bars]}]}``, ``[{symbol, result:[...]}]`` or a flat list."""
    data = payload
    if isinstance(data, dict):
        data = data.get("result", data.get("data", []))
    rows: list[dict] = []
    for item in data or []:
        if isinstance(item, dict) and isinstance(item.get("result"), list):
            rows.extend(item["result"])
        elif isinstance(item, dict):
            rows.append(item)
    out = []
    shift = dt.timedelta(minutes=1) if bar_time_is_end else dt.timedelta(0)
    for r in rows:
        o, h, l, c = (_f(r.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or r.get("time") is None:
            continue
        out.append(Bar(parse_time(r["time"]) - shift, o, h, l, c, _f(r.get("volume")) or 0.0))
    out.sort(key=lambda b: b.start)
    dedup: dict[dt.datetime, Bar] = {b.start: b for b in out}
    return list(dedup.values())


def parse_book(payload: Any) -> BookSnapshot:
    data = payload
    if isinstance(data, list):
        data = data[0] if data else {}
    if isinstance(data, dict) and "bids" not in data and isinstance(data.get("result"), (dict, list)):
        return parse_book(data["result"])
    data = data or {}

    def side(key):
        lv = []
        for x in data.get(key) or []:
            p, s = _f(x.get("price")), _f(x.get("size", x.get("volume", x.get("quantity"))))
            if p is not None and s is not None:
                lv.append((p, s))
        return lv

    return BookSnapshot.from_lists(side("bids"), side("asks"))


def parse_position(payload: Any, symbol: str) -> tuple[int, Optional[float]]:
    data = payload
    if isinstance(data, dict):
        data = data.get("holdings", data.get("positions", data.get("result", data.get("data", []))))
    for p in data or []:
        if not isinstance(p, dict) or str(p.get("symbol", "")).upper() != symbol.upper():
            continue
        qty = _f(p.get("quantity", p.get("qty", p.get("position")))) or 0.0
        side = str(p.get("position_side", p.get("side", p.get("direction", "")))).upper()
        if side in ("SHORT", "SELL", "SELL_SHORT") and qty > 0:
            qty = -qty
        return int(round(qty)), _f(p.get("cost_price", p.get("avg_price", p.get("average_price"))))
    return 0, None


def parse_equity(payload: Any) -> float:
    data = payload if isinstance(payload, dict) else {}
    for k in ("total_net_liquidation_value", "net_liquidation_value", "total_asset",
              "net_liquidation", "total_cash_balance"):
        v = _f(data.get(k))
        if v is not None:
            return v
    for a in data.get("account_currency_assets") or []:
        v = _f(a.get("net_liquidation_value")) or _f(a.get("cash_balance"))
        if v is not None:
            return v
    raise ValueError(f"no equity field in balance payload keys={sorted(data)}")


_STATUS = {"SUBMITTED": "SUBMITTED", "PARTIAL_FILLED": "PARTIAL_FILLED", "PARTIAL FILLED": "PARTIAL_FILLED",
           "FILLED": "FILLED", "CANCELLED": "CANCELLED", "CANCELED": "CANCELLED", "FAILED": "FAILED",
           "REJECTED": "FAILED", "EXPIRED": "CANCELLED", "PENDING": "SUBMITTED", "WORKING": "SUBMITTED"}


def parse_order(payload: Any, client_id: str) -> OrderState:
    data = payload if isinstance(payload, dict) else {}
    orders = data.get("orders") or [data]
    o = orders[0] if orders else {}
    status = _STATUS.get(str(o.get("status", data.get("status", ""))).upper(), "UNKNOWN")
    filled = int(round(_f(o.get("filled_quantity", o.get("filled_qty"))) or 0))
    return OrderState(client_id, status, filled, _f(o.get("filled_price", o.get("avg_filled_price"))))


# --------------------------------------------------------------------------- Webull
UAT_ENDPOINTS = {  # Webull test environment (from Webull's own MCP server)
    "api": "us-openapi-alb.uat.webullbroker.com",
    "quotes-api": "us-openapi-quotes-api.uat.webullbroker.com",
    "events-api": "us-openapi-events.uat.webullbroker.com",
}


class WebullBroker:
    CATEGORY = "US_FUTURES"

    def __init__(self, app_key: str, app_secret: str, account_id: str, region: str = "us",
                 environment: str = "prod", token_dir: Optional[str] = None,
                 bar_time_is_end: bool = False):
        from webull.core.client import ApiClient
        from webull.data.data_client import DataClient
        from webull.trade.trade_client import TradeClient

        self.account_id = account_id
        self.bar_time_is_end = bar_time_is_end
        self.api = ApiClient(app_key, app_secret, region)
        if token_dir:
            self.api.set_token_dir(token_dir)
        if environment == "uat":
            for api_type, host in UAT_ENDPOINTS.items():
                self.api.add_endpoint(region, host, api_type)
        self.trade = TradeClient(self.api)
        self.data = DataClient(self.api)

    @staticmethod
    def _json(resp) -> Any:
        if getattr(resp, "status_code", 200) != 200:
            raise RuntimeError(f"Webull HTTP {resp.status_code}: {getattr(resp, 'text', '')[:300]}")
        return resp.json()

    # market data
    def bars(self, symbol: str, start: dt.datetime, end: dt.datetime) -> list[Bar]:
        """1m bars with start <= bar.start < end, paging in 1200-bar windows."""
        out: list[Bar] = []
        cur = start
        while cur < end:
            nxt = min(end, cur + dt.timedelta(minutes=1200))
            ms = lambda t: int(t.replace(tzinfo=ET).timestamp() * 1000)
            resp = self.data.futures_market_data.get_futures_history_bars(
                symbol, self.CATEGORY, "M1", count="1200", real_time_required=False,
                start_time=ms(cur), end_time=ms(nxt))
            out.extend(parse_bars(self._json(resp), self.bar_time_is_end))
            cur = nxt
        keep = {b.start: b for b in out if start <= b.start < end}
        return [keep[k] for k in sorted(keep)]

    def book(self, symbol: str, depth: int = 10) -> BookSnapshot:
        return parse_book(self._json(self.data.futures_market_data.get_futures_depth(
            symbol, self.CATEGORY, depth=depth)))

    def contracts(self, root: str) -> Any:
        return self._json(self.data.instrument.get_futures_instrument_by_code(root, self.CATEGORY, "MONTHLY"))

    # account
    def position(self, symbol: str) -> tuple[int, Optional[float]]:
        return parse_position(self._json(self.trade.account_v2.get_account_position(self.account_id)), symbol)

    def equity(self) -> float:
        return parse_equity(self._json(self.trade.account_v2.get_account_balance(self.account_id)))

    # orders
    def place(self, symbol, side, qty, order_type, limit_price=None, stop_price=None, tag=""):
        cid = new_client_id(tag)
        order = {
            "combo_type": "NORMAL", "client_order_id": cid, "symbol": symbol,
            "instrument_type": "FUTURES", "market": "US", "order_type": order_type,
            "quantity": str(int(qty)), "side": "BUY" if side > 0 else "SELL",
            "time_in_force": "DAY", "entrust_type": "QTY",
        }
        if limit_price is not None:
            order["limit_price"] = f"{limit_price:.10g}"
        if stop_price is not None:
            order["stop_price"] = f"{stop_price:.10g}"
        self._json(self.trade.order_v3.place_order(self.account_id, [order]))
        log.info("ORDER %s %s %s x%d %s lim=%s stop=%s", cid, symbol, order["side"], qty,
                 order_type, limit_price, stop_price)
        return cid

    def cancel(self, client_id: str) -> None:
        try:
            self._json(self.trade.order_v3.cancel_order(self.account_id, client_id))
        except Exception as exc:  # already filled / gone
            log.warning("cancel %s: %s", client_id, exc)

    def order(self, client_id: str) -> OrderState:
        return parse_order(self._json(self.trade.order_v3.get_order_detail(self.account_id, client_id)), client_id)

    def probe(self, root: str, symbol: str, signal_symbol: Optional[str] = None) -> dict:
        """Raw payloads for a first-run sanity check (no orders)."""
        now = dt.datetime.now(ET).replace(tzinfo=None, second=0, microsecond=0)
        res: dict[str, Any] = {}
        calls = {}
        if signal_symbol:
            for cat in StockBars.CATEGORIES:
                calls[f"signal_bars_last5_{cat}"] = (lambda c=cat: self.data.market_data.get_batch_history_bar(
                    [signal_symbol], c, "M1", count="5"))
                calls[f"signal_snapshot_{cat}"] = (lambda c=cat: self.data.market_data.get_snapshot(
                    signal_symbol, c))
        calls.update({
            "accounts": lambda: self.trade.account_v2.get_account_list(),
            "balance": lambda: self.trade.account_v2.get_account_balance(self.account_id),
            "positions": lambda: self.trade.account_v2.get_account_position(self.account_id),
            "contracts": lambda: self.data.instrument.get_futures_instrument_by_code(root, self.CATEGORY, "MONTHLY"),
            "bars_last5": lambda: self.data.futures_market_data.get_futures_history_bars(
                symbol, self.CATEGORY, "M1", count="5", real_time_required=False),
            "depth": lambda: self.data.futures_market_data.get_futures_depth(symbol, self.CATEGORY, depth=5),
            "ticks": lambda: self.data.futures_market_data.get_futures_tick(symbol, self.CATEGORY, count="5"),
        })
        for k, fn in calls.items():
            try:
                res[k] = self._json(fn())
            except Exception as exc:
                res[k] = f"ERROR: {exc}"
        res["local_time_et"] = now.isoformat()
        return res


class StockBars:
    """1m RTH bars for a stock/ETF signal symbol (e.g. QQQ) from Webull.

    Requests one 09:30-16:00 window per weekday (<= 390 bars, under the
    1200-bar cap) instead of paging through nights and weekends. The category
    QQQ needs (US_STOCK or US_ETF) is not documented, so the first one that
    returns bars is remembered.
    """
    CATEGORIES = ("US_STOCK", "US_ETF")

    def __init__(self, wb: "WebullBroker", open_t: dt.time = dt.time(9, 30), close_t: dt.time = dt.time(16, 0)):
        self.wb = wb
        self.open_t, self.close_t = open_t, close_t
        self.category: Optional[str] = None

    def _fetch(self, symbol: str, start: dt.datetime, end: dt.datetime) -> list[Bar]:
        ms = lambda t: int(t.replace(tzinfo=ET).timestamp() * 1000)
        cats = [self.category] if self.category else list(self.CATEGORIES)
        last_exc: Optional[Exception] = None
        for cat in cats:
            try:
                resp = self.wb.data.market_data.get_batch_history_bar(
                    [symbol], cat, "M1", count="1200", real_time_required=False,
                    start_time=ms(start), end_time=ms(end))
                bars = parse_bars(self.wb._json(resp), self.wb.bar_time_is_end)
            except Exception as exc:
                last_exc = exc
                continue
            if bars or self.category:
                if not self.category and bars:
                    self.category = cat
                    log.info("signal %s bars use category %s", symbol, cat)
                return bars
        if last_exc and not self.category:
            raise last_exc
        return []

    def bars(self, symbol: str, start: dt.datetime, end: dt.datetime) -> list[Bar]:
        out: list[Bar] = []
        d = start.date()
        while d <= end.date():
            if d.weekday() < 5:
                lo = max(start, dt.datetime.combine(d, self.open_t))
                hi = min(end, dt.datetime.combine(d, self.close_t))
                if lo < hi:
                    out.extend(b for b in self._fetch(symbol, lo, hi) if lo <= b.start < hi)
            d += dt.timedelta(days=1)
        keep = {b.start: b for b in out}
        return [keep[k] for k in sorted(keep)]


# --------------------------------------------------------------------------- paper
class PaperBroker:
    """Real market data from ``data_source``; fills simulated locally.

    Marketable limits fill at the touch (never better than the limit); passive
    limits never fill (so the engine always exercises its cross fallback);
    MARKET fills at the touch; stops rest and are never triggered here -- the
    strategy's own disaster-stop signal flattens instead.

    Without futures data (``price_fn`` given), MARKET orders fill at
    ``price_fn()`` -- in the free setup that is the last QQQ close x 41, an
    *estimate* of the MNQ price, so paper P&L is approximate.
    """

    def __init__(self, data_source, point_value: float, equity: float = 50_000.0,
                 price_fn=None, slippage: float = 0.0, fee_per_side: float = 0.0,
                 state_path: Optional[Path] = None, reset: bool = False):
        self.src = data_source
        self.point_value = point_value
        self.price_fn = price_fn
        self.slippage = slippage
        self.fee_per_side = fee_per_side
        self.state_path = Path(state_path) if state_path else None
        self.start_balance = equity
        self._equity = equity
        self.fees_paid = 0.0
        self.created = dt.datetime.now(ET).strftime("%Y-%m-%d %H:%M")
        self._pos: dict[str, tuple[int, Optional[float]]] = {}
        self._orders: dict[str, OrderState] = {}
        if self.state_path and self.state_path.exists() and not reset:
            self._load()
        self._save()

    # persistence: the paper account survives restarts (balance, fees, open position)
    def _load(self) -> None:
        st = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.start_balance = float(st["start_balance"])
        self._equity = float(st["balance"])
        self.fees_paid = float(st.get("fees_paid", 0.0))
        self.created = st.get("created", self.created)
        self._pos = {k: (int(q), a) for k, (q, a) in (st.get("positions") or {}).items() if q}

    def _save(self) -> None:
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "start_balance": round(self.start_balance, 2), "balance": round(self._equity, 2),
            "net_pnl": round(self._equity - self.start_balance, 2), "fees_paid": round(self.fees_paid, 2),
            "positions": {k: [q, a] for k, (q, a) in self._pos.items() if q},
            "created": self.created, "updated": dt.datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"),
        }, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def bars(self, symbol, start, end):
        return self.src.bars(symbol, start, end)

    def book(self, symbol, depth=10):
        return self.src.book(symbol, depth)

    def position(self, symbol):
        return self._pos.get(symbol, (0, None))

    def equity(self):
        return self._equity

    def place(self, symbol, side, qty, order_type, limit_price=None, stop_price=None, tag=""):
        cid = new_client_id(tag)
        if order_type == "STOP_LOSS":
            self._orders[cid] = OrderState(cid, "SUBMITTED", 0, None)
            return cid
        if order_type == "MARKET" and self.price_fn is not None:
            px = self.price_fn() + side * self.slippage
            self._fill(symbol, side, qty, px)
            self._orders[cid] = OrderState(cid, "FILLED", qty, px)
            log.info("PAPER FILL %s %s x%d @ %.4f (estimated)", symbol, "BUY" if side > 0 else "SELL", qty, px)
            return cid
        bk = self.book(symbol)
        touch = bk.best_ask if side > 0 else bk.best_bid
        marketable = order_type == "MARKET" or (
            limit_price is not None and (limit_price >= touch if side > 0 else limit_price <= touch))
        if not bk.valid or not marketable:
            self._orders[cid] = OrderState(cid, "SUBMITTED", 0, None)
            return cid
        self._fill(symbol, side, qty, touch)
        self._orders[cid] = OrderState(cid, "FILLED", qty, touch)
        log.info("PAPER FILL %s %s x%d @ %.4f", symbol, "BUY" if side > 0 else "SELL", qty, touch)
        return cid

    def _fill(self, symbol, side, qty, price):
        fee = self.fee_per_side * qty
        self._equity -= fee
        self.fees_paid += fee
        q, avg = self._pos.get(symbol, (0, None))
        new_q = q + side * qty
        if q == 0 or (q > 0) == (side > 0):
            avg = ((avg or 0) * abs(q) + price * qty) / abs(new_q)
        else:
            closed = min(abs(q), qty)
            self._equity += closed * (price - avg) * (1 if q > 0 else -1) * self.point_value
            avg = price if new_q and (new_q > 0) != (q > 0) else (avg if new_q else None)
        self._pos[symbol] = (new_q, avg if new_q else None)
        self._save()

    def cancel(self, client_id):
        st = self._orders.get(client_id)
        if st and not st.done:
            self._orders[client_id] = OrderState(client_id, "CANCELLED", st.filled_qty, st.avg_price)

    def order(self, client_id):
        return self._orders.get(client_id, OrderState(client_id, "UNKNOWN", 0, None))
