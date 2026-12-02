"""Tests for the Webull noise-area futures bot (strategy, book, parsing, engine)."""
from __future__ import annotations

import datetime as dt
import json
import math

import pytest

from src.futures.broker import (OrderState, parse_bars, parse_book, parse_equity, parse_order,
                                parse_position)
from src.futures.engine import EngineConfig, FuturesEngine
from src.futures.instruments import SPECS, front_month, session_close
from src.futures.noise_area import (Bar, NoiseAreaParams, NoiseAreaSession, build_context,
                                    size_contracts, split_sessions)
from src.futures.orderbook import (BookSnapshot, ExecutionParams, liquidity_check,
                                   marketable_price, plan_entry)

MNQ = SPECS["MNQ"]
OPEN = MNQ.session_open


# --------------------------------------------------------------------------- helpers
def session_bars(day: dt.date, path) -> list[Bar]:
    """390 one-minute bars; ``path(i)`` gives the close of bar i (open = previous close)."""
    out, prev = [], path(0)
    for i in range(390):
        c = path(i)
        ts = dt.datetime.combine(day, OPEN) + dt.timedelta(minutes=i)
        out.append(Bar(ts, prev, max(prev, c) + 0.25, min(prev, c) - 0.25, c, 100.0))
        prev = c
    return out


def weekdays(end: dt.date, n: int) -> list[dt.date]:
    out, d = [], end
    while len(out) < n:
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return sorted(out)


def quiet_history(today: dt.date, n=16, base=20000.0):
    """Prior sessions that wiggle +-0.1% around the open: sigma ~ 0.0005-0.001."""
    days = weekdays(today, n)
    hist = []
    for k, d in enumerate(days):
        b = base * (1 + 0.002 * ((k % 3) - 1))
        hist.append(session_bars(d, lambda i, b=b: b * (1 + 0.001 * math.sin(i / 7))))
    return hist


def trend_day(today: dt.date, prev_close: float, up=True, reverse_at=None):
    """Opens at prev_close, trends 1.5% by 11:00, optionally reverses hard after ``reverse_at``."""
    sgn = 1 if up else -1

    def path(i):
        p = prev_close * (1 + sgn * 0.015 * min(i, 90) / 90)
        if reverse_at is not None and i > reverse_at:
            p *= 1 - sgn * 0.02 * min(i - reverse_at, 30) / 30
        return round(p * 4) / 4
    return session_bars(today, path)


TODAY = dt.date(2026, 11, 18)  # Wednesday


# --------------------------------------------------------------------------- instruments
def test_front_month_rolls_before_expiry():
    assert front_month("MNQ", dt.date(2026, 12, 1)) == "MNQZ6"
    assert front_month("MNQ", dt.date(2026, 12, 11)) == "MNQH7"   # Dec 18 expiry - 8d roll
    assert front_month("MNQ", dt.date(2027, 1, 5)) == "MNQH7"
    assert front_month("MCL", dt.date(2026, 12, 1)) == "MCLF7"
    assert front_month("MGC", dt.date(2026, 12, 1)) == "MGCG7"


def test_early_close_and_tick_rounding():
    assert session_close(MNQ, dt.date(2026, 11, 27)) == dt.time(13, 0)  # day after Thanksgiving
    assert session_close(MNQ, dt.date(2026, 12, 24)) == dt.time(13, 0)
    assert session_close(MNQ, dt.date(2026, 12, 23)) == dt.time(16, 0)
    assert MNQ.round_to_tick(20000.13) == 20000.25
    assert MNQ.point_value == 2.0


# --------------------------------------------------------------------------- strategy
def test_context_requires_full_history_and_uses_only_prior_sessions():
    p = NoiseAreaParams()
    hist = quiet_history(TODAY, n=10)
    assert build_context(hist, OPEN, p) is None
    hist = quiet_history(TODAY)
    ctx = build_context(hist, OPEN, p)
    assert ctx.prev_close == hist[-1][-1].close
    assert 0 < ctx.sigma[29] < 0.0025
    assert ctx.daily_vol > 0


def test_long_entry_only_at_check_time_then_eod_flatten():
    ctx = build_context(quiet_history(TODAY), OPEN, NoiseAreaParams())
    s = NoiseAreaSession(ctx, NoiseAreaParams(), OPEN, dt.time(16, 0))
    sigs = []
    for b in trend_day(TODAY, ctx.prev_close):
        for x in s.on_bar(b):
            sigs.append((b.start.time(), x))
    entries = [(t, x) for t, x in sigs if x.action == "ENTER"]
    assert entries[0][0] == dt.time(9, 59)            # bar ending 10:00 = first check
    assert entries[0][1].side == +1 and entries[0][1].price > entries[0][1].upper
    assert sigs[-1][1].action == "EXIT" and sigs[-1][1].reason == "EOD_FLATTEN"
    assert sigs[-1][0] == dt.time(15, 58)
    assert s.position == 0 and s.flattened


def test_trailing_exit_below_vwap_and_short_side():
    p = NoiseAreaParams(disaster_stop_pct=0)
    ctx = build_context(quiet_history(TODAY), OPEN, p)
    s = NoiseAreaSession(ctx, p, OPEN, dt.time(16, 0))
    out = [x for b in trend_day(TODAY, ctx.prev_close, reverse_at=150) for x in s.on_bar(b)]
    assert [x.reason for x in out if x.action == "EXIT"][0] == "TRAIL_LONG"
    s2 = NoiseAreaSession(ctx, p, OPEN, dt.time(16, 0))
    out2 = [x for b in trend_day(TODAY, ctx.prev_close, up=False) for x in s2.on_bar(b)]
    assert out2[0].action == "ENTER" and out2[0].side == -1


def test_disaster_stop_fires_intrabar():
    p = NoiseAreaParams(disaster_stop_pct=0.005)
    ctx = build_context(quiet_history(TODAY), OPEN, p)
    s = NoiseAreaSession(ctx, p, OPEN, dt.time(16, 0))
    bars = trend_day(TODAY, ctx.prev_close)
    for b in bars[:30]:
        s.on_bar(b)
    assert s.position == 1
    stop = s.stop_price
    crash = Bar(bars[30].start, bars[29].close, bars[29].close, stop - 5, stop - 2, 100)
    sig = s.on_bar(crash)
    assert sig[0].reason == "DISASTER_STOP" and sig[0].price == pytest.approx(stop)


def test_size_contracts_fixed_default_respects_leverage_cap():
    p = NoiseAreaParams()
    assert size_contracts(50_000, 26_000, 2.0, 0.03, p, 1) == 1      # high vol does not block fixed size
    assert size_contracts(50_000, 26_000, 2.0, 0.03, p, 5) == 3      # 4x leverage cap: 200k / 52k
    assert size_contracts(10_000, 26_000, 2.0, 0.01, p, 1) == 0      # 1 contract > 4x equity -> skip


def test_size_contracts_vol_target_and_caps():
    p = NoiseAreaParams(sizing="voltarget", target_daily_vol=0.02, max_leverage=4)
    # 1% daily vol -> 2x leverage; $100k * 2 / ($20k * 2) = 5 contracts, capped at 3
    assert size_contracts(100_000, 20_000, 2.0, 0.01, p, 3) == 3
    assert size_contracts(100_000, 20_000, 2.0, 0.01, p, 10) == 5
    assert size_contracts(10_000, 20_000, 2.0, 0.01, p, 3) == 0  # too small -> skip
    assert size_contracts(100_000, 20_000, 2.0, 0.001, p, 99) == 10  # leverage cap 4x


# --------------------------------------------------------------------------- order book
def book(bid=100.0, ask=100.25, bsz=10, asz=10, levels=5):
    return BookSnapshot.from_lists([(bid - 0.25 * i, bsz) for i in range(levels)],
                                   [(ask + 0.25 * i, asz) for i in range(levels)])


def test_book_metrics_and_liquidity_gate():
    b = book(bsz=30, asz=10)
    assert b.spread_ticks(0.25) == 1 and b.imbalance(1) == pytest.approx(0.5)
    assert liquidity_check(book(ask=101.0), +1, 1, 0.25, ExecutionParams())[0] is False  # 4-tick spread
    assert liquidity_check(book(asz=0.5), +1, 1, 0.25, ExecutionParams())[0] is False      # thin asks
    assert liquidity_check(BookSnapshot((), ()), +1, 1, 0.25, ExecutionParams())[0] is False


def test_entry_plan_passive_when_queue_favours_us_else_cross():
    ex = ExecutionParams()
    pl = plan_entry(book(bsz=40, asz=10), +1, 1, 0.25, ex)
    assert pl.ok and pl.passive and pl.limit_price == 100.0
    pl = plan_entry(book(bsz=10, asz=40), +1, 1, 0.25, ex)
    assert pl.ok and not pl.passive and pl.limit_price == pytest.approx(100.25 + 2 * 0.25)
    assert marketable_price(book(), -1, 0.25, 2) == pytest.approx(99.5)


# --------------------------------------------------------------------------- parsing
def test_parse_bars_envelope_epoch_ms_and_end_stamp():
    t = int(dt.datetime(2026, 11, 18, 15, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)  # 10:00 ET
    payload = {"result": [{"symbol": "MNQZ6", "result": [
        {"time": t, "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "7"},
        {"time": str(t - 60000), "open": "1", "high": "1", "low": "1", "close": "1", "volume": "1"}]}]}
    bars = parse_bars(payload)
    assert [b.start.time() for b in bars] == [dt.time(9, 59), dt.time(10, 0)]
    assert bars[1].close == 1.5 and bars[1].volume == 7
    assert parse_bars(payload, bar_time_is_end=True)[1].start.time() == dt.time(9, 59)
    assert parse_bars([{"time": "2026-11-18T10:00:00-05:00", "open": 1, "high": 1, "low": 1,
                        "close": 1}])[0].start == dt.datetime(2026, 11, 18, 10, 0)


def test_parse_book_position_order_equity():
    bk = parse_book({"symbol": "MNQZ6", "bids": [{"price": "99.75", "size": "3"}, {"price": "100", "size": "5"}],
                     "asks": [{"price": "100.25", "size": "4"}]})
    assert bk.best_bid == 100 and bk.best_ask == 100.25 and bk.valid
    assert parse_position([{"symbol": "MNQZ6", "quantity": "2", "position_side": "SHORT",
                            "cost_price": "20000"}], "MNQZ6") == (-2, 20000.0)
    assert parse_position([{"symbol": "MNQZ6", "quantity": "-1"}], "MNQZ6") == (-1, None)
    assert parse_position([], "MNQZ6") == (0, None)
    st = parse_order({"client_order_id": "x", "orders": [{"status": "PARTIAL FILLED",
                                                          "filled_quantity": "1", "filled_price": "100.5"}]}, "x")
    assert st == OrderState("x", "PARTIAL_FILLED", 1, 100.5)
    assert parse_equity({"total_net_liquidation_value": "51234.5"}) == 51234.5


# --------------------------------------------------------------------------- engine
class FakeBroker:
    """Bars come from a script; the book sits one tick around the last completed close."""

    def __init__(self, bars, equity=200_000.0, fill=True, spread_ticks=1):
        self.all_bars = bars
        self.now = None
        self._equity = equity
        self.fill = fill
        self.spread_ticks = spread_ticks
        self.pos = (0, None)
        self.orders: dict[str, OrderState] = {}
        self.placed: list[dict] = []
        self.cancelled: list[str] = []

    def bars(self, symbol, start, end):
        return [b for b in self.all_bars if start <= b.start < end
                and (self.now is None or b.start + dt.timedelta(minutes=1) <= self.now)]

    def last(self):
        done = [b for b in self.all_bars if self.now is None or b.start + dt.timedelta(minutes=1) <= self.now]
        return done[-1].close

    def book(self, symbol, depth=10):
        p = self.last()
        return book(p, p + 0.25 * self.spread_ticks, 10, 10)

    def position(self, symbol):
        return self.pos

    def equity(self):
        return self._equity

    def place(self, symbol, side, qty, order_type, limit_price=None, stop_price=None, tag=""):
        cid = f"o{len(self.placed)}"
        self.placed.append(dict(cid=cid, side=side, qty=qty, type=order_type, limit=limit_price, stop=stop_price))
        if order_type == "STOP_LOSS" or not self.fill:
            self.orders[cid] = OrderState(cid, "SUBMITTED", 0, None)
            return cid
        bk = self.book(symbol)
        touch = bk.best_ask if side > 0 else bk.best_bid
        if order_type == "LIMIT" and (limit_price < touch if side > 0 else limit_price > touch):
            self.orders[cid] = OrderState(cid, "SUBMITTED", 0, None)  # passive: rests
            return cid
        q, _ = self.pos
        nq = q + side * qty
        self.pos = (nq, touch if nq else None)
        self.orders[cid] = OrderState(cid, "FILLED", qty, touch)
        return cid

    def cancel(self, cid):
        self.cancelled.append(cid)
        st = self.orders[cid]
        if not st.done:
            self.orders[cid] = OrderState(cid, "CANCELLED", st.filled_qty, st.avg_price)

    def order(self, cid):
        return self.orders[cid]


def make_engine(tmp_path, broker, **kw):
    cfg = EngineConfig(spec=MNQ, symbol="MNQZ6", max_contracts=1, log_dir=tmp_path, **kw)
    clock = {"now": None}
    eng = FuturesEngine(broker, cfg, sleep=lambda s: None, clock=lambda: clock["now"])
    return eng, clock


def drive(eng, broker, clock, start: dt.datetime, end: dt.datetime):
    t = start
    while t <= end:
        broker.now = clock["now"] = t + dt.timedelta(seconds=3)
        eng.step(clock["now"])
        t += dt.timedelta(minutes=1)


def scenario(reverse_at=None, up=True):
    hist = quiet_history(TODAY)
    prev_close = hist[-1][-1].close
    today = trend_day(TODAY, prev_close, up=up, reverse_at=reverse_at)
    return [b for s in hist for b in s] + today


def test_engine_full_day_enters_places_stop_exits_and_journals(tmp_path):
    fb = FakeBroker(scenario(reverse_at=150))
    eng, clock = make_engine(tmp_path, fb)
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)), dt.datetime.combine(TODAY, dt.time(16, 1)))
    types = [p["type"] for p in fb.placed]
    assert types[:2] == ["LIMIT", "STOP_LOSS"]                    # entry then resting disaster stop
    assert fb.placed[1]["side"] == -1 and fb.placed[1]["stop"] < fb.placed[0]["limit"]
    assert fb.placed[1]["cid"] in fb.cancelled                     # stop cancelled before the exit
    assert fb.pos[0] == 0 and eng.trade is None and eng.done_for_day
    rows = [json.loads(x) for x in (tmp_path / "futures_trades.jsonl").read_text().splitlines()]
    assert rows[0]["side"] == "LONG" and rows[0]["exit_reason"] == "TRAIL_LONG"


def test_engine_unfilled_entry_leaves_strategy_flat(tmp_path):
    fb = FakeBroker(scenario(), fill=False)
    eng, clock = make_engine(tmp_path, fb)
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)), dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert eng.trade is None and eng.session.position == 0
    assert all(p["type"] != "STOP_LOSS" for p in fb.placed)
    assert all(p["cid"] in fb.cancelled for p in fb.placed)        # every unfilled order cancelled


def test_engine_skips_wide_spread_and_zero_size(tmp_path):
    fb = FakeBroker(scenario(), spread_ticks=8)
    eng, clock = make_engine(tmp_path, fb)
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)), dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert fb.placed == [] and eng.session.position == 0
    fb2 = FakeBroker(scenario(), equity=1_000.0)
    eng2, clock2 = make_engine(tmp_path / "b", fb2)
    drive(eng2, fb2, clock2, dt.datetime.combine(TODAY, dt.time(9, 25)), dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert fb2.placed == []


def test_engine_stale_bar_cannot_open_but_restart_adopts_position(tmp_path):
    fb = FakeBroker(scenario())
    eng, clock = make_engine(tmp_path, fb)
    # Bot starts at 10:05: the 10:00 signal is in the warmup replay and must not trade.
    broker_now = dt.datetime.combine(TODAY, dt.time(10, 5, 3))
    fb.now = clock["now"] = broker_now
    eng.step(broker_now)
    assert fb.placed == [] and eng.session.position == 0
    # A second process starting while the broker holds a long adopts it and rests a stop.
    fb.pos = (1, 20100.0)
    eng2, clock2 = make_engine(tmp_path, fb)
    clock2["now"] = broker_now
    eng2.step(broker_now)
    assert eng2.trade.side == 1 and eng2.session.position == 1
    assert fb.placed[-1]["type"] == "STOP_LOSS"


def test_engine_daily_loss_limit_blocks_new_entries(tmp_path):
    fb = FakeBroker(scenario())
    eng, clock = make_engine(tmp_path, fb, max_daily_loss_pct=0.01)
    fb.now = clock["now"] = dt.datetime.combine(TODAY, dt.time(9, 25))
    eng.step(clock["now"])
    eng.realized_today = -5_000.0
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 26)), dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert fb.placed == []


def test_split_sessions_drops_overnight_bars():
    bars = [Bar(dt.datetime(2026, 11, 18, 3, 0), 1, 1, 1, 1, 1),
            Bar(dt.datetime(2026, 11, 18, 9, 30), 1, 1, 1, 1, 1),
            Bar(dt.datetime(2026, 11, 18, 16, 0), 1, 1, 1, 1, 1)]
    s = split_sessions(bars, OPEN, lambda d: dt.time(16, 0))
    assert [b.start.time() for b in s[dt.date(2026, 11, 18)]] == [dt.time(9, 30)]


def test_engine_retries_prepare_and_failed_exit(tmp_path):
    fb = FakeBroker(scenario(reverse_at=150))
    eng, clock = make_engine(tmp_path, fb)
    real_bars = fb.bars
    fb.bars = lambda *a: (_ for _ in ()).throw(RuntimeError("HTTP 500"))
    clock["now"] = fb.now = dt.datetime.combine(TODAY, dt.time(9, 25, 3))
    with pytest.raises(RuntimeError):
        eng.step(clock["now"])
    assert eng.day is None                      # will prepare again next poll
    fb.bars = real_bars
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 26)), dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert eng.trade is not None and eng.trade.side == 1
    real_place = fb.place
    fb.place = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("HTTP 503"))
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(10, 2)), dt.datetime.combine(TODAY, dt.time(12, 31)))
    assert eng.pending_exit == "TRAIL_LONG" and eng.trade is not None and eng.session.position == 1
    fb.place = real_place
    drive(eng, fb, clock, dt.datetime.combine(TODAY, dt.time(12, 32)), dt.datetime.combine(TODAY, dt.time(12, 33)))
    assert eng.trade is None and eng.pending_exit is None and fb.pos[0] == 0


# --------------------------------------------------------------------------- free setup: QQQ signals, MNQ market orders
RATIO = 41.0


class SignalData:
    """QQQ-level 1m bars (the scenario divided by RATIO), visible only once complete."""

    def __init__(self, bars):
        self.all = [Bar(b.start, b.open / RATIO, b.high / RATIO, b.low / RATIO, b.close / RATIO, b.volume)
                    for b in bars]
        self.now = None
        self.calls = []

    def bars(self, symbol, start, end):
        self.calls.append(symbol)
        return [b for b in self.all if start <= b.start < end
                and (self.now is None or b.start + dt.timedelta(minutes=1) <= self.now)]


class NoBookBroker(FakeBroker):
    """No futures data: book() is forbidden; MARKET fills at QQQ x 41 + 1 tick."""

    def __init__(self, sig: SignalData, **kw):
        super().__init__([], **kw)
        self.sig = sig

    def book(self, symbol, depth=10):
        raise AssertionError("free mode must not read the futures order book")

    def bars(self, symbol, start, end):
        raise AssertionError("free mode must read bars from the signal source")

    def place(self, symbol, side, qty, order_type, limit_price=None, stop_price=None, tag=""):
        cid = f"o{len(self.placed)}"
        self.placed.append(dict(cid=cid, side=side, qty=qty, type=order_type, limit=limit_price, stop=stop_price))
        if order_type != "MARKET" or not self.fill:
            self.orders[cid] = OrderState(cid, "SUBMITTED", 0, None)
            return cid
        done = [b for b in self.sig.all if b.start + dt.timedelta(minutes=1) <= self.now]
        px = MNQ.round_to_tick(done[-1].close * RATIO) + side * MNQ.tick_size
        q, _ = self.pos
        self.pos = (q + side * qty, px if q + side * qty else None)
        self.orders[cid] = OrderState(cid, "FILLED", qty, px)
        return cid


def make_free_engine(tmp_path, sig, broker, **kw):
    cfg = EngineConfig(spec=MNQ, symbol="MNQZ6", signal_symbol="QQQ", signal_to_contract=RATIO,
                       max_contracts=1, log_dir=tmp_path, **kw)
    clock = {"now": None}
    eng = FuturesEngine(broker, cfg, sleep=lambda s: None, clock=lambda: clock["now"], data=sig)
    return eng, clock


def drive_free(eng, sig, broker, clock, start, end):
    t = start
    while t <= end:
        sig.now = broker.now = clock["now"] = t + dt.timedelta(seconds=3)
        eng.step(clock["now"])
        t += dt.timedelta(minutes=1)


def test_free_mode_trades_mnq_at_market_from_qqq_signals(tmp_path):
    sig = SignalData(scenario(reverse_at=150))
    fb = NoBookBroker(sig)
    eng, clock = make_free_engine(tmp_path, sig, fb)
    drive_free(eng, sig, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)),
               dt.datetime.combine(TODAY, dt.time(16, 1)))
    assert set(sig.calls) == {"QQQ"}
    types = [p["type"] for p in fb.placed]
    assert types[:3] == ["MARKET", "STOP_LOSS", "MARKET"]
    entry_fill = fb.orders["o0"].avg_price
    assert entry_fill > 15_000                                   # MNQ units, not QQQ
    assert fb.placed[1]["stop"] == MNQ.round_to_tick(entry_fill * (1 - 0.015))
    assert fb.placed[1]["cid"] in fb.cancelled and fb.pos[0] == 0
    row = json.loads((tmp_path / "futures_trades.jsonl").read_text().splitlines()[0])
    assert row["signal_symbol"] == "QQQ" and row["exit_reason"] == "TRAIL_LONG"
    assert 300 < row["signal_entry"] < 1000                      # QQQ units
    exit_fill = fb.orders["o2"].avg_price
    assert row["pnl_usd"] == pytest.approx((exit_fill - entry_fill) * 2.0)


def test_free_mode_sizing_uses_contract_price(tmp_path):
    sig = SignalData(scenario())
    fb = NoBookBroker(sig, equity=8_000.0)   # 1 MNQ ~ $41k notional > 4 x $8k
    eng, clock = make_free_engine(tmp_path, sig, fb)
    drive_free(eng, sig, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)),
               dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert fb.placed == []


def test_free_mode_restart_keeps_signal_entry(tmp_path):
    sig = SignalData(scenario())
    fb = NoBookBroker(sig)
    eng, clock = make_free_engine(tmp_path, sig, fb)
    drive_free(eng, sig, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)),
               dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert eng.trade is not None
    sig_entry, fill = eng.trade.signal_entry, eng.trade.entry_price
    eng2, clock2 = make_free_engine(tmp_path, sig, fb)
    clock2["now"] = sig.now = fb.now = dt.datetime.combine(TODAY, dt.time(10, 7, 3))
    eng2.step(clock2["now"])
    assert eng2.trade.signal_entry == sig_entry and eng2.trade.entry_price == fill
    assert eng2.session.entry_price == sig_entry and eng2.session.position == 1


def test_stock_bars_per_day_windows_and_category_fallback():
    from types import SimpleNamespace
    from src.futures.broker import StockBars

    calls = []

    def get_batch_history_bar(symbols, cat, timespan, count, real_time_required, start_time, end_time):
        calls.append((cat, start_time))
        if cat == "US_STOCK":
            raise RuntimeError("HTTP 417 category")
        t0 = dt.datetime.fromtimestamp(start_time / 1000, tz=dt.timezone.utc)
        rows = [{"time": int((t0 + dt.timedelta(minutes=i)).timestamp() * 1000), "open": 1, "high": 1,
                 "low": 1, "close": 1, "volume": 1} for i in range(3)]
        return SimpleNamespace(status_code=200, json=lambda: {"result": [{"symbol": "QQQ", "result": rows}]})

    wb = SimpleNamespace(data=SimpleNamespace(market_data=SimpleNamespace(get_batch_history_bar=get_batch_history_bar)),
                         _json=lambda r: r.json(), bar_time_is_end=False)
    sb = StockBars(wb)
    # Fri Nov 20 -> Mon Nov 23 2026: weekend skipped, one window per weekday.
    out = sb.bars("QQQ", dt.datetime(2026, 11, 20, 9, 30), dt.datetime(2026, 11, 23, 16, 0))
    assert sb.category == "US_ETF"
    assert [c for c, _ in calls] == ["US_STOCK", "US_ETF", "US_ETF"]
    assert [b.start for b in out][:2] == [dt.datetime(2026, 11, 20, 9, 30), dt.datetime(2026, 11, 20, 9, 31)]
    assert {b.start.date() for b in out} == {dt.date(2026, 11, 20), dt.date(2026, 11, 23)}


def test_paper_broker_market_fill_uses_estimate():
    from src.futures.broker import PaperBroker

    pb = PaperBroker(None, 2.0, 50_000, price_fn=lambda: 25_000.0, slippage=0.25)
    cid = pb.place("MNQZ6", +1, 1, "MARKET")
    assert pb.order(cid).avg_price == 25_000.25 and pb.position("MNQZ6") == (1, 25_000.25)
    pb.place("MNQZ6", -1, 1, "MARKET")
    assert pb.position("MNQZ6")[0] == 0 and pb.equity() == pytest.approx(50_000 - 1.0)
