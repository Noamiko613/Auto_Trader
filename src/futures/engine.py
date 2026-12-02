"""Live state machine for the noise-area futures bot.

Per trading day:
  1. ``prepare``: resolve the contract, load the prior sessions' 1m bars from
     the broker, build the noise table / prior close / daily vol, replay any
     bars already printed today (restart), and adopt the broker position.
  2. ``step(now)``: ingest newly *completed* 1m bars in order, feed them to
     the strategy, and execute its ENTER / EXIT signals.
  3. After the flatten bar: verify flat, cancel working orders, journal.

Two data setups:

* ``signal_symbol`` set (default live setup, e.g. ``QQQ``): the strategy runs
  on that symbol's 1m bars (Webull's free Nasdaq Basic feed) and the bot
  trades the futures contract with MARKET orders -- no futures data
  subscription needed. This is also exactly what was backtested (QQQ bars).
* ``signal_symbol`` None: the strategy runs on the futures contract's own bars
  and entries use the order book (liquidity gate, passive vs cross). Needs
  Webull's paid CME OpenAPI data.

Strategy prices (``session.entry_price``, bands, disaster check) are in signal
units; trade prices, the broker stop and P&L are in contract units from real
fills. Fill verification: a submitted order is not a fill.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from .broker import Broker, OrderState
from .instruments import FuturesSpec, front_month, is_trading_day, next_trading_day, session_close
from .noise_area import (Bar, NoiseAreaParams, NoiseAreaSession, Signal, build_context,
                         size_contracts, split_sessions)
from .orderbook import ExecutionParams, marketable_price, plan_entry, still_favourable

log = logging.getLogger("futures.engine")
ET = ZoneInfo("America/New_York")


@dataclass
class EngineConfig:
    spec: FuturesSpec
    symbol: Optional[str] = None             # contract override, e.g. MNQZ6
    signal_symbol: Optional[str] = None      # e.g. "QQQ": signals from its bars, MARKET orders
    signal_to_contract: float = 1.0          # price ratio, for sizing only (NQ/QQQ ~ 41)
    params: NoiseAreaParams = field(default_factory=NoiseAreaParams)
    execution: ExecutionParams = field(default_factory=ExecutionParams)
    max_contracts: int = 1
    max_daily_loss_pct: float = 0.03         # of equity; blocks new entries
    history_calendar_days: int = 35
    max_bar_lag_s: float = 90.0              # older check bars may exit, not enter
    fill_wait_s: float = 6.0
    poll_s: float = 1.0
    log_dir: Path = Path("logs")
    prepare_lead_min: int = 20               # load history this long before the open
    fee_per_side: float = 0.0                # est. commission+fees per contract per side
    mode: str = "LIVE"                       # LIVE or PAPER, written to the journal


@dataclass
class OpenTrade:
    side: int
    qty: int
    entry_price: float                       # contract units (real fill)
    entry_time: str
    stop_id: Optional[str] = None
    entry_note: str = ""
    signal_entry: float = 0.0                # signal units (strategy's view)


class FuturesEngine:
    def __init__(self, broker: Broker, cfg: EngineConfig,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], dt.datetime] | None = None,
                 data=None):
        self.b = broker
        self.data = data or broker          # anything with .bars(symbol, start, end)
        self.cfg = cfg
        self.spec = cfg.spec
        self.sleep = sleep
        self.clock = clock or (lambda: dt.datetime.now(ET).replace(tzinfo=None))
        self.day: Optional[dt.date] = None
        self.symbol: Optional[str] = None
        self.session: Optional[NoiseAreaSession] = None
        self.last_bar_start: Optional[dt.datetime] = None
        self.trade: Optional[OpenTrade] = None
        self.realized_today = 0.0
        self.start_equity = 0.0
        self.done_for_day = False
        self.no_trade_reason: Optional[str] = None
        self.pending_exit: Optional[str] = None
        self.idle_reason: Optional[str] = None
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        self.journal_path = cfg.log_dir / "futures_trades.jsonl"
        self.state_path = cfg.log_dir / "futures_state.json"

    # ------------------------------------------------------------------ day setup
    def open_dt(self, day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, self.spec.session_open)

    def close_dt(self, day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, session_close(self.spec, day))

    @property
    def free_mode(self) -> bool:
        return self.cfg.signal_symbol is not None

    @property
    def bar_symbol(self) -> str:
        return self.cfg.signal_symbol or self.symbol

    def prepare(self, day: dt.date) -> None:
        try:
            self._prepare(day)
        except Exception:
            self.day, self.session = None, None  # retry on the next poll
            raise

    def _prepare(self, day: dt.date) -> None:
        self.day, self.done_for_day, self.no_trade_reason = day, False, None
        self.pending_exit = None
        self.trade, self.realized_today, self.session, self.last_bar_start = None, 0.0, None, None
        self.symbol = self.cfg.symbol or front_month(self.spec.root, day)
        start = self.open_dt(day - dt.timedelta(days=self.cfg.history_calendar_days))
        bars = self.data.bars(self.bar_symbol, start, self.open_dt(day))
        sessions = split_sessions(bars, self.spec.session_open, lambda d: session_close(self.spec, d))
        prior = [sessions[d] for d in sorted(sessions) if d < day]
        ctx = build_context(prior, self.spec.session_open, self.cfg.params)
        if ctx is None:
            self.no_trade_reason = f"only {len(prior)} prior sessions of history"
            log.warning("NO TRADE %s %s: %s", day, self.symbol, self.no_trade_reason)
            return
        self.session = NoiseAreaSession(ctx, self.cfg.params, self.spec.session_open,
                                        session_close(self.spec, day))
        self.start_equity = self.b.equity()
        log.info("PREPARED %s trade=%s signal=%s prev_close=%.2f daily_vol=%.4f sigma_minutes=%d equity=%.2f",
                 day, self.symbol, self.bar_symbol, ctx.prev_close, ctx.daily_vol, len(ctx.sigma), self.start_equity)
        self._restore_state()

    def _restore_state(self) -> None:
        """Replay bars already printed today (warmup), then adopt the broker position."""
        now = self.clock()
        if now > self.open_dt(self.day):
            for bar in self._completed_bars(now):
                self.session.on_bar(bar)   # warmup: signals are not executed
                self.last_bar_start = bar.start
        qty, avg = self.b.position(self.symbol)
        saved = self._load_state()
        if qty:
            side = 1 if qty > 0 else -1
            same = saved if saved and saved.get("side") == side else {}
            last = self.session.last_bar.close if self.session.last_bar else 0.0
            sig_px = same.get("signal_entry") or last
            self.session.mark_entered(side, sig_px)
            self.trade = OpenTrade(side, abs(qty), same.get("entry_price") or avg or 0.0,
                                   same.get("entry_time", now.isoformat()),
                                   same.get("stop_id"), "adopted on restart", sig_px)
            log.warning("ADOPTED broker position %s x%d @ %.2f", self.symbol, qty, self.trade.entry_price)
            if not self.trade.stop_id:
                self._place_stop()
        else:
            if self.session.position:
                log.info("warmup replay ended %s but broker is flat; strategy set flat",
                         "long" if self.session.position > 0 else "short")
            self.session.mark_flat()
            if saved and saved.get("side"):
                log.warning("state file had an open %s trade but the broker is flat "
                            "(closed while the bot was down?); not journaled",
                            "LONG" if saved["side"] > 0 else "SHORT")
            if saved and saved.get("stop_id"):
                self.b.cancel(saved["stop_id"])
        self._save_state()

    # ------------------------------------------------------------------ main step
    def _completed_bars(self, now: dt.datetime) -> list[Bar]:
        start = self.last_bar_start + dt.timedelta(minutes=1) if self.last_bar_start else self.open_dt(self.day)
        end = min(now.replace(second=0, microsecond=0), self.close_dt(self.day))
        if end <= start:
            return []
        return [b for b in self.data.bars(self.bar_symbol, start, end)
                if b.start + dt.timedelta(minutes=1) <= now and b.start >= start]

    def prep_dt(self, day: dt.date) -> dt.datetime:
        return self.open_dt(day) - dt.timedelta(minutes=self.cfg.prepare_lead_min)

    def next_wake(self, now: dt.datetime) -> Optional[dt.datetime]:
        """When the bot next needs market data, or None if it is active now.

        Idle = weekend/holiday, before the pre-open preparation, or the day is
        done (or has no trade). No Webull calls are made while idle.
        """
        today = now.date()
        if is_trading_day(today) and now < self.prep_dt(today):
            return self.prep_dt(today)
        active_today = (is_trading_day(today) and self.day == today and self.session is not None
                        and not self.done_for_day)
        if active_today or (is_trading_day(today) and self.day != today and now < self.close_dt(today)):
            return None
        if self.trade is not None or self.pending_exit:
            return None
        return self.prep_dt(next_trading_day(today))

    def step(self, now: Optional[dt.datetime] = None) -> None:
        now = now or self.clock()
        today = now.date()
        if self.trade is None and not self.pending_exit:
            if not is_trading_day(today):
                self.idle_reason = "weekend" if today.weekday() >= 5 else "market holiday"
                return
            if self.day != today and (now < self.prep_dt(today) or now >= self.close_dt(today)):
                self.idle_reason = "before pre-open" if now < self.prep_dt(today) else "session over"
                return
        self.idle_reason = None
        if self.day != today:
            self.prepare(today)
        if self.session is None or self.done_for_day:
            return
        if self.pending_exit and self.trade is not None:
            log.warning("retrying failed exit (%s)", self.pending_exit)
            self._safe_exit(self.pending_exit)
        for bar in self._completed_bars(now):
            self.last_bar_start = bar.start
            lag = (now - (bar.start + dt.timedelta(minutes=1))).total_seconds()
            for sig in self.session.on_bar(bar):
                self._act(sig, bar, lag)
        if self.session.flattened or now >= self.close_dt(self.day):
            self._end_of_day()

    def _act(self, sig: Signal, bar: Bar, lag: float) -> None:
        log.info("SIGNAL %s %s %s px=%.2f ub=%.2f lb=%.2f vwap=%.2f bar=%s lag=%.0fs",
                 sig.action, sig.side or "", sig.reason, sig.price, sig.upper, sig.lower, sig.vwap,
                 bar.start.strftime("%H:%M"), lag)
        if sig.action == "EXIT":
            self._safe_exit(sig.reason)
            return
        why = self._entry_block(lag)
        if why:
            log.info("ENTRY SKIPPED: %s", why)
            self.session.mark_flat()
            return
        try:
            self._enter(sig.side, sig.price)
        except Exception:
            log.exception("entry failed; syncing to the broker position")
            self._sync_after_error()

    def _safe_exit(self, reason: str) -> None:
        try:
            self._exit(reason)
            self.pending_exit = None
        except Exception:
            log.exception("exit failed; will retry every poll")
            self.pending_exit = reason
            if self.trade is not None:
                self.session.mark_entered(self.trade.side, self.trade.entry_price)

    def _sync_after_error(self) -> None:
        try:
            qty, avg = self.b.position(self.symbol)
        except Exception:
            log.exception("position check failed too; assuming flat until next sync")
            qty, avg = 0, None
        if qty and self.trade is None:
            side = 1 if qty > 0 else -1
            sig_px = self.session.last_bar.close
            self.session.mark_entered(side, sig_px)
            self.trade = OpenTrade(side, abs(qty), avg or 0.0, self.clock().isoformat(),
                                   entry_note="synced after error", signal_entry=sig_px)
            self._place_stop()
        elif not qty:
            self.trade = None
            self.session.mark_flat()
        self._save_state()

    def _entry_block(self, lag: float) -> Optional[str]:
        if lag > self.cfg.max_bar_lag_s:
            return f"stale bar ({lag:.0f}s late)"
        if self.trade is not None:
            return "already in a position"
        limit = self.cfg.max_daily_loss_pct * self.start_equity
        if limit > 0 and self.realized_today <= -limit:
            return f"daily loss limit hit ({self.realized_today:.2f})"
        return None

    # ------------------------------------------------------------------ entries
    def _enter(self, side: int, ref_price: float) -> None:
        ctx = self.session.ctx
        equity = self.b.equity()
        contract_px = ref_price * self.cfg.signal_to_contract
        qty = size_contracts(equity, contract_px, self.spec.point_value, ctx.daily_vol,
                             self.cfg.params, self.cfg.max_contracts)
        if qty <= 0:
            log.info("ENTRY SKIPPED: size 0 (equity %.0f, notional %.0f, daily vol %.4f)",
                     equity, self.spec.notional(contract_px), ctx.daily_vol)
            self.session.mark_flat()
            return
        if self.free_mode:
            filled, avg, note = self._enter_market(side, qty)
        else:
            filled, avg, note = self._enter_with_book(side, qty)
        if filled <= 0:
            log.warning("ENTRY NOT FILLED; staying flat")
            self.session.mark_flat()
            return
        self.session.mark_entered(side, ref_price)
        self.trade = OpenTrade(side, filled, avg, self.clock().isoformat(), entry_note=note,
                               signal_entry=ref_price)
        log.info("ENTERED %s %s x%d @ %.2f (signal %s @ %.2f)", self.symbol, "LONG" if side > 0 else "SHORT",
                 filled, avg, self.bar_symbol, ref_price)
        self._place_stop()
        self._save_state()

    def _enter_market(self, side: int, qty: int) -> tuple[int, float, str]:
        st = self._work(self.b.place(self.symbol, side, qty, "MARKET", tag="em"), self.cfg.fill_wait_s * 2)
        return st.filled_qty, st.avg_price or 0.0, "market"

    def _enter_with_book(self, side: int, qty: int) -> tuple[int, float, str]:
        ex, tick = self.cfg.execution, self.spec.tick_size
        waited = 0.0
        while True:
            book = self.b.book(self.symbol)
            plan = plan_entry(book, side, qty, tick, ex)
            if plan.ok or waited >= ex.liquidity_wait_s:
                break
            self.sleep(2.0)
            waited += 2.0
        if not plan.ok:
            log.info("ENTRY SKIPPED: liquidity (%s)", plan.reason)
            return 0, 0.0, ""
        log.info("ENTRY PLAN %s x%d: %s", "LONG" if side > 0 else "SHORT", qty, plan.reason)
        filled, cost = 0, 0.0
        if plan.passive:
            st = self._work(self.b.place(self.symbol, side, qty, "LIMIT", limit_price=plan.limit_price, tag="ep"),
                            ex.passive_wait_s, lambda: not still_favourable(self.b.book(self.symbol), side, ex))
            filled, cost = st.filled_qty, (st.avg_price or plan.limit_price) * st.filled_qty
        if filled < qty:
            book = self.b.book(self.symbol)
            if book.valid:
                px = self.spec.round_to_tick(marketable_price(book, side, tick, ex.cross_slippage_ticks))
                st = self._work(self.b.place(self.symbol, side, qty - filled, "LIMIT", limit_price=px, tag="ex"),
                                self.cfg.fill_wait_s)
                filled += st.filled_qty
                cost += (st.avg_price or px) * st.filled_qty
        note = f"{'passive' if plan.passive else 'cross'}; {plan.reason}"
        return filled, (cost / filled if filled else 0.0), note

    def _place_stop(self) -> None:
        """Rest a STOP_LOSS at the disaster level, priced off the real contract fill."""
        pct = self.cfg.params.disaster_stop_pct
        if pct <= 0 or self.trade is None:
            return
        if self.trade.entry_price <= 0:
            log.error("no fill price for %s; no broker stop (bar-close disaster check still applies)", self.symbol)
            return
        px = self.spec.round_to_tick(self.trade.entry_price * (1 - pct * self.trade.side))
        try:
            self.trade.stop_id = self.b.place(self.symbol, -self.trade.side, self.trade.qty, "STOP_LOSS",
                                              stop_price=px, tag="st")
        except Exception as exc:  # the strategy's own disaster-stop signal still applies
            log.error("STOP ORDER FAILED (%s); relying on bar-close disaster check", exc)

    def _work(self, cid: str, wait_s: float, abort: Callable[[], bool] | None = None) -> OrderState:
        """Poll an order until filled or ``wait_s``; cancel the rest and re-check once."""
        waited = 0.0
        st = self.b.order(cid)
        while not st.done and waited < wait_s:
            if abort and abort():
                break
            self.sleep(self.cfg.poll_s)
            waited += self.cfg.poll_s
            st = self.b.order(cid)
        if not st.done:
            self.b.cancel(cid)
            self.sleep(self.cfg.poll_s)
            st = self.b.order(cid)  # a fill can land between the last poll and the cancel
        return st

    # ------------------------------------------------------------------ exits
    def _exit(self, reason: str) -> None:
        if self.trade is None:
            return
        t = self.trade
        if t.stop_id:
            self.b.cancel(t.stop_id)
            st = self.b.order(t.stop_id)
            if st.filled_qty:
                log.warning("broker stop %s already filled x%d @ %s", t.stop_id, st.filled_qty, st.avg_price)
        qty, _ = self.b.position(self.symbol)
        remaining = abs(qty) if qty and (qty > 0) == (t.side > 0) else 0
        stop_px = self.b.order(t.stop_id).avg_price if t.stop_id else None
        filled, cost = t.qty - remaining, (stop_px or 0.0) * (t.qty - remaining)
        ex, tick = self.cfg.execution, self.spec.tick_size
        for attempt in range(2):
            if remaining <= 0:
                break
            book = None if self.free_mode else self.b.book(self.symbol)
            if attempt == 0 and book is not None and book.valid:
                px = self.spec.round_to_tick(marketable_price(book, -t.side, tick, ex.cross_slippage_ticks))
                st = self._work(self.b.place(self.symbol, -t.side, remaining, "LIMIT", limit_price=px, tag="xl"),
                                self.cfg.fill_wait_s)
            else:
                st = self._work(self.b.place(self.symbol, -t.side, remaining, "MARKET", tag="xm"),
                                self.cfg.fill_wait_s * 2)
            filled += st.filled_qty
            cost += (st.avg_price or 0.0) * st.filled_qty
            remaining -= st.filled_qty
        if remaining > 0:
            log.error("EXIT INCOMPLETE: %d contracts still open on %s -- check the broker", remaining, self.symbol)
            self.trade.qty = remaining
            self.session.mark_entered(t.side, t.entry_price)  # keep managing it
            self._place_stop()
            self._save_state()
            return
        if filled and cost:
            exit_px = cost / filled
        else:
            exit_px = t.entry_price
            log.error("no exit fill price reported for %s; P&L recorded as 0 -- check Webull", self.symbol)
        gross = (exit_px - t.entry_price) * t.side * t.qty * self.spec.point_value if t.entry_price else 0.0
        fees = 2 * self.cfg.fee_per_side * t.qty
        pnl = gross - fees
        self.realized_today += pnl
        self._journal(t, exit_px, reason, pnl, gross, fees)
        log.info("EXITED %s %s x%d @ %.2f (%s) pnl=$%.2f day=$%.2f", self.symbol,
                 "LONG" if t.side > 0 else "SHORT", t.qty, exit_px, reason, pnl, self.realized_today)
        self.trade = None
        self.session.mark_flat()
        self._save_state()

    def _end_of_day(self) -> None:
        if self.trade is not None:
            self._safe_exit("EOD_FLATTEN")
            if self.trade is not None:
                return  # exit failed; step() retries next poll before marking the day done
        qty, _ = self.b.position(self.symbol)
        if qty and self.trade is None:
            log.error("broker still shows %d %s after flatten; sending MARKET close", qty, self.symbol)
            self._work(self.b.place(self.symbol, -1 if qty > 0 else 1, abs(qty), "MARKET", tag="eod"),
                       self.cfg.fill_wait_s * 2)
        if not self.done_for_day:
            log.info("DAY DONE %s %s realized=$%.2f", self.day, self.symbol, self.realized_today)
        self.done_for_day = True
        self._save_state()

    # ------------------------------------------------------------------ persistence
    def _journal(self, t: OpenTrade, exit_px: float, reason: str, pnl: float,
                 gross: Optional[float] = None, fees: float = 0.0) -> None:
        last = self.session.last_bar.close if self.session and self.session.last_bar else None
        row = {"date": str(self.day), "symbol": self.symbol, "signal_symbol": self.bar_symbol,
               "signal_entry": round(t.signal_entry, 4), "signal_exit": last,
               "side": "LONG" if t.side > 0 else "SHORT",
               "qty": t.qty, "entry_time": t.entry_time, "entry_price": round(t.entry_price, 4),
               "exit_time": self.clock().isoformat(), "exit_price": round(exit_px, 4),
               "exit_reason": reason, "pnl_usd": round(pnl, 2),
               "gross_usd": round(pnl if gross is None else gross, 2), "fees_usd": round(fees, 2),
               "mode": self.cfg.mode, "entry_note": t.entry_note}
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def _save_state(self) -> None:
        st = {"date": str(self.day), "symbol": self.symbol, "realized_today": self.realized_today,
              "done_for_day": self.done_for_day}
        if self.trade:
            st.update(asdict(self.trade))
        self.state_path.write_text(json.dumps(st, indent=2), encoding="utf-8")

    def _load_state(self) -> Optional[dict]:
        try:
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if st.get("date") != str(self.day) or st.get("symbol") != self.symbol:
            return None
        self.realized_today = float(st.get("realized_today", 0.0))
        return st
