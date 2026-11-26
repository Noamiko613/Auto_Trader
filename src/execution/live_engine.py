"""Live Trading Engine for the Premarket Retest Strategy.

The engine consumes completed 1-minute bars, builds session-isolated 5-minute
bars, and manages the full state machine (IDLE -> ARMED -> IN_POSITION).

Rules implemented here (see the Automation Report):
  * Premarket levels are the true 04:00-09:30 high/low, bootstrapped from the
    broker when the daemon starts mid-session.
  * Breakout confirmation uses a **completed 5-minute close**, not a 1-minute
    close.
  * A retest requires an actual touch of the level: the wick must reach the
    level and the candle must close back on the breakout side.
  * The initial stop is level -/+ $0.05. The exit trigger is the first
    **5-minute close** back through the stop. Wicks do not stop the trade out.
  * Backup invalidation: an intrabar blow-through of more than 0.5 x ATR
    beyond the stop exits immediately to cap gap risk.
  * T1 trims 50% on the first print of the session HOD/LOD (bar extreme), and
    the stop moves to breakeven. The runner trails under the prior completed
    5-minute low (long) / over the prior completed 5-minute high (short).
  * Discipline: one position at a time, max 2 entries/day, no new entries
    after a losing/failed setup, and a hard 15:30 ET flatten.

All indicators are computed from the current session only. A rolling buffer
that crosses midnight must never contaminate VWAP, EMA, ATR, or the 5-minute
resample.
"""
import datetime
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from .alpaca_executor import AlpacaOptionsExecutor
from .trade_logger import TradeLogger
from ..strategy.state_machine import StrategyState, SetupType, TradeDirection

ET_TZ = "America/New_York"

# ─── Strategy constants (kept in one place so tests and live share them) ───
STOP_BUFFER = 0.05              # initial stop: level -/+ $0.05
PENETRATION_CAP = 0.12          # maximum wick penetration through a retest level
MAX_EXTENSION_ATR = 1.5         # setup expires if price runs this far without retesting
MAX_RETEST_MINUTES = 60         # setup expires 60 minutes after confirmation
MIN_ROOM_TO_TARGET_ATR = 0.5    # require this much room to the session extreme
BLOWTHROUGH_ATR = 0.5           # intrabar stop backup distance
TRAIL_BUFFER = 0.03             # buffer beyond the prior 5-minute low/high
EMA_TRAIL_BUFFER = 0.08         # 9-EMA trail buffer
MIN_ATR = 0.35

# ─── Profitability package (feature/profitability-fixes) ───
# The original stop was a thesis stop. It did not cap realised risk: a 5m close
# through the level, a gap, or a wide option spread could turn a $0.10 stop into
# a 1.20-point loss. These constants add a real risk unit and the filters that
# were validated against the 10-trade journal.
REJECTION_BUFFER_ATR = 0.10      # retest close must clear the level by this much
REJECTION_CLOSE_FRACTION = 0.66  # close in the top/bottom third of the retest candle
MAX_RETEST_RANGE_ATR = 1.5       # reject a retest candle wider than this
MIN_RELATIVE_VOLUME = 1.0        # confirmation 5m volume vs 20-bar average
MAX_ENTRY_DISTANCE_ATR = 0.50    # do not chase a close this far beyond the level
MAX_GAP_PCT = 0.03               # skip only extreme news gaps (3.0%)
HARD_STOP_ATR = 0.50             # real risk unit: 0.5 x ATR from entry
HARD_STOP_WICK_BUFFER = 0.25     # keep the 1R stop beyond the thesis stop
MIN_RISK_POINTS = 0.20           # never size against a sub-noise risk unit
MAX_ATR_PCT = 0.03               # cap opening-range ATR outliers (3% of price)
MIN_T1_R = 1.5                   # skip a setup whose T1 is closer than this
T2_MIN_R = 2.0                   # never put T2 closer than 2R
T2_MAX_R = 3.0                   # cap an over-extended PM-range T2 at 3R
T1_TRIM_FRACTION = 1.0 / 3.0     # keep 2/3 of the position for the runner
OPTION_DELTA_ITM = 0.80          # conservative delta for deep-ITM contracts
OPTION_DELTA_ATM = 0.55          # conservative delta for ATM contracts


def _normalize_timestamp(value) -> pd.Timestamp:
    """Return a tz-naive America/New_York timestamp."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(ET_TZ).tz_localize(None)
    return ts


def _normalize_bar(bar: Dict[str, Any]) -> Dict[str, Any]:
    ts = _normalize_timestamp(bar["timestamp"])
    return {
        "timestamp": ts,
        "open": float(bar.get("open", 0.0)),
        "high": float(bar.get("high", 0.0)),
        "low": float(bar.get("low", 0.0)),
        "close": float(bar.get("close", 0.0)),
        "volume": float(bar.get("volume", 0.0) or 0.0),
    }


def _is_rth(ts: pd.Timestamp) -> bool:
    minutes = ts.hour * 60 + ts.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def _is_premarket(ts: pd.Timestamp) -> bool:
    minutes = ts.hour * 60 + ts.minute
    return 4 * 60 <= minutes < 9 * 60 + 30


@dataclass
class AssetState:
    symbol: str
    enable_type_b: bool
    require_confluence_a: bool
    direction_filter: str
    max_loss_per_trade: float
    description: str

    # State tracking
    state: StrategyState = StrategyState.IDLE
    current_date: Optional[datetime.date] = None
    pmh: float = 0.0
    pml: float = 0.0
    day_open: float = 0.0
    prior_close: float = 0.0
    daily_gated: bool = False
    opening_gates_evaluated: bool = False
    daily_trade_count: int = 0
    traded_levels_today: set = field(default_factory=set)

    # Setup armed tracking
    setup_type: Optional[SetupType] = None
    direction: Optional[TradeDirection] = None
    retest_level: float = 0.0
    confirmation_price: float = 0.0
    max_extension: float = 0.0
    min_extension: float = 0.0
    armed_time: Optional[datetime.datetime] = None
    armed_bars: int = 0
    is_confluence_a_plus: bool = False
    last_5m_ts: Optional[pd.Timestamp] = None
    last_stop_hold_ts: Optional[pd.Timestamp] = None
    room_gate_warned: bool = False
    weak_retest_warned: bool = False
    chase_warned: bool = False
    index_trend_warned: bool = False
    confirmation_rel_volume: float = 0.0
    retest_level_source: str = "PM"
    confirmation_high: float = 0.0
    confirmation_low: float = 0.0
    confirmation_5m_ts: Optional[pd.Timestamp] = None
    last_continuation_5m_ts: Optional[pd.Timestamp] = None

    # Position tracking
    contract_symbol: Optional[str] = None
    contract_type: str = "CALL"
    entry_time: Optional[datetime.datetime] = None
    entry_underlying_price: float = 0.0
    entry_option_price: float = 0.0
    contracts_initial: int = 0
    contracts_open: int = 0
    t1_hit: bool = False
    target_hod_lod: float = 0.0
    target_t2: float = 0.0
    t2_trail_active: bool = False
    be_locked: bool = False
    t2_trail_best: float = 0.0
    stop_price: float = 0.0
    initial_stop_price: float = 0.0
    initial_risk_points: float = 0.0
    hard_stop_price: float = 0.0
    planned_risk_dollars: float = 0.0
    entry_retest_high: float = 0.0
    entry_retest_low: float = 0.0
    mfe_points: float = 0.0
    mae_points: float = 0.0
    mfe_option_price: float = 0.0
    mae_option_price: float = 0.0
    trade_id: Optional[str] = None
    entry_reason_desc: str = ""
    banked_trim_pnl: float = 0.0
    runner_pnl_banked: float = 0.0
    runner_qty_exited: int = 0


class LiveTradingEngine:
    """Real-time engine for the Premarket Retest Strategy.

    Execution discipline:
      * max 2 entries per day globally
      * no new entries after a losing or failed setup
      * only one open position across all symbols
      * hard flatten at 15:30 ET
    """

    GLOBAL_DAILY_MAX_TRADES = 2

    def __init__(
        self,
        symbols: Optional[List[str]] = None,
        contract_mode: str = "itm",
        paper: bool = True,
        dry_run: bool = False,
        contracts: int = 2,
        log_callback=None,
        stock_client=None,
        risk_budget: float = 0.0,
        max_contracts: int = 3,
        entry_start_time: datetime.time = datetime.time(9, 35),
        min_t1_r: float = 0.0,
        t1_trim_fraction: float = 0.5,
        t2_min_r: float = 0.0,
        t2_max_r: float = 0.0,
        hard_stop_atr: float = HARD_STOP_ATR,
        require_rejection_candle: bool = False,
        min_relative_volume: float = 0.0,
        max_entry_distance_atr: float = 0.0,
        max_gap_pct: float = MAX_GAP_PCT,
        require_index_trend: bool = False,
        enable_near_retest: bool = False,
        near_retest_trigger_atr: float = 1.5,
        enable_continuation: bool = False,
        max_continuation_entry_atr: float = 1.0,
        continuation_stop_atr: float = 1.0,
        enable_t2_trail: bool = False,
        t2_trail_atr: float = 0.5,
        t2_trail_momentum_atr: float = 0.0,
        breakeven_at_r: float = 0.0,
        max_option_spread: float = 0.15,
        max_option_spread_pct: float = 0.0075,
        min_option_open_interest: int = 100,
    ):
        self.symbols = symbols or ["QQQ", "SPY"]
        self.contract_mode = contract_mode
        self.paper = paper
        self.dry_run = dry_run
        self.contracts = contracts
        self.log_callback = log_callback or self._default_log
        self.stock_client = stock_client

        # Risk / profitability controls. Defaults preserve the original
        # behaviour for unit tests; run_live_trader.py opts into the full
        # package explicitly.
        self.risk_budget = float(risk_budget)
        self.max_contracts = max(1, int(max_contracts))
        self.entry_start_time = entry_start_time
        self.min_t1_r = float(min_t1_r)
        self.t1_trim_fraction = min(0.9, max(0.1, float(t1_trim_fraction)))
        self.t2_min_r = float(t2_min_r)
        self.t2_max_r = float(t2_max_r)
        self.hard_stop_atr = max(0.0, float(hard_stop_atr))
        self.require_rejection_candle = bool(require_rejection_candle)
        self.min_relative_volume = float(min_relative_volume)
        self.max_entry_distance_atr = float(max_entry_distance_atr)
        self.max_gap_pct = max(0.0, float(max_gap_pct))
        self.require_index_trend = bool(require_index_trend)
        self.enable_near_retest = bool(enable_near_retest)
        self.near_retest_trigger_atr = max(0.0, float(near_retest_trigger_atr))
        self.enable_continuation = bool(enable_continuation)
        self.max_continuation_entry_atr = max(0.0, float(max_continuation_entry_atr))
        self.continuation_stop_atr = max(0.1, float(continuation_stop_atr))
        self.enable_t2_trail = bool(enable_t2_trail)
        self.t2_trail_atr = max(0.05, float(t2_trail_atr))
        self.t2_trail_momentum_atr = max(0.0, float(t2_trail_momentum_atr))
        # Pre-T1 profit protection: once the trade has moved this many R in
        # favour, the stop moves to entry and exits on a 1-minute close back
        # through it (0 = off). Replay of the live config showed 52% of
        # hard-stop losers had been +0.5R and 28% +1R before reversing.
        self.breakeven_at_r = max(0.0, float(breakeven_at_r))
        self.max_option_spread = float(max_option_spread)
        self.max_option_spread_pct = float(max_option_spread_pct)
        self.min_option_open_interest = int(min_option_open_interest)

        # ATR is the one indicator that may be seeded from the prior session.
        # VWAP/EMA remain strictly session-isolated in _session_bars().
        self.atr_history: Dict[str, List[float]] = {s: [] for s in self.symbols}

        self.executor = (
            AlpacaOptionsExecutor(
                paper=paper,
                max_option_spread=self.max_option_spread,
                max_option_spread_pct=self.max_option_spread_pct,
                min_option_open_interest=self.min_option_open_interest,
            )
            if not dry_run
            else None
        )
        self.trade_logger = TradeLogger(log_dir="logs")

        # Global daily discipline state
        self.global_trade_count: int = 0
        self.global_trade_date: Optional[datetime.date] = None
        self.had_loss_today: bool = False
        self.premarket_bootstrapped: Dict[str, datetime.date] = {}

        # Empirical asset profiles
        self.profiles: Dict[str, AssetState] = {
            "QQQ": AssetState(
                symbol="QQQ",
                enable_type_b=False,
                require_confluence_a=False,
                direction_filter="both",
                max_loss_per_trade=0.0,
                description="Type A PM level retests in both directions",
            ),
            "AMD": AssetState(
                symbol="AMD",
                enable_type_b=True,
                require_confluence_a=False,
                direction_filter="both",
                max_loss_per_trade=0.0,
                description="Type A + Type B VWAP retests in both directions",
            ),
            "AAPL": AssetState(
                symbol="AAPL",
                enable_type_b=False,
                require_confluence_a=False,
                direction_filter="long_only",
                max_loss_per_trade=100.0,
                description="Type A longs-only with $100 loss cap",
            ),
            "SPY": AssetState(
                symbol="SPY",
                enable_type_b=True,
                require_confluence_a=True,
                direction_filter="long_only",
                max_loss_per_trade=0.0,
                description="A+ Confluence + Type B longs-only",
            ),
            "TSLA": AssetState(
                symbol="TSLA",
                enable_type_b=False,
                require_confluence_a=False,
                direction_filter="both",
                max_loss_per_trade=150.0,
                description="Type A breakout retests with $150 loss cap",
            ),
            "NVDA": AssetState(
                symbol="NVDA",
                enable_type_b=False,
                require_confluence_a=True,
                direction_filter="long_only",
                max_loss_per_trade=80.0,
                description="Confluence longs with tight $80 loss cap",
            ),
        }

        # Filter down to requested symbols
        self.assets = {s: self.profiles[s] for s in self.symbols if s in self.profiles}
        for s in self.symbols:
            if s not in self.assets:
                self.assets[s] = AssetState(
                    symbol=s,
                    enable_type_b=True,
                    require_confluence_a=False,
                    direction_filter="both",
                    max_loss_per_trade=0.0,
                    description="Standard configuration",
                )

        # Bar storage for indicator calculations. Keep enough history for one
        # full extended session (premarket + RTH) so a 500-bar buffer can never
        # silently drop the morning VWAP accumulation.
        self.bars_1m: Dict[str, pd.DataFrame] = {s: pd.DataFrame() for s in self.symbols}
        self.trade_log: List[Dict[str, Any]] = []

    def _default_log(self, text: str):
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{now_str}] {text}")

    # ─── Session / bar helpers ───

    def _append_bar(self, symbol: str, bar: Dict[str, Any]):
        row = pd.DataFrame(
            [{
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "close": bar["close"],
                "volume": bar["volume"],
            }],
            index=pd.DatetimeIndex([bar["timestamp"]], name="timestamp"),
        )
        df = self.bars_1m.get(symbol)
        if df is None or df.empty:
            df = row
        else:
            df = pd.concat([df, row])
            df = df[~df.index.duplicated(keep="last")].sort_index()
            if len(df) > 2000:
                df = df.iloc[-2000:]
        self.bars_1m[symbol] = df

    def _session_bars(
        self,
        symbol: str,
        dt: pd.Timestamp,
        include_bar: Optional[Dict[str, Any]] = None,
    ) -> pd.DataFrame:
        """Return current-session RTH 1-minute bars only.

        This is the single most important isolation guard in the engine: a
        multi-day buffer must never leak yesterday's VWAP/EMA/ATR into today.
        """
        df = self.bars_1m.get(symbol)
        if df is None:
            df = pd.DataFrame()

        if not df.empty:
            idx = pd.DatetimeIndex(df.index)
            mask = (idx.date == dt.date()) & (idx.hour * 60 + idx.minute >= 9 * 60 + 30) & (
                idx.hour * 60 + idx.minute < 16 * 60
            )
            session = df.loc[mask].copy()
        else:
            session = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

        if include_bar is not None and _is_rth(include_bar["timestamp"]):
            row = pd.DataFrame(
                [{
                    "open": include_bar["open"],
                    "high": include_bar["high"],
                    "low": include_bar["low"],
                    "close": include_bar["close"],
                    "volume": include_bar["volume"],
                }],
                index=pd.DatetimeIndex([include_bar["timestamp"]], name="timestamp"),
            )
            session = pd.concat([session, row]) if not session.empty else row
            session = session[~session.index.duplicated(keep="last")].sort_index()

        return session

    def _resample_5m(self, session_1m: pd.DataFrame) -> pd.DataFrame:
        """Resample 1-minute RTH bars into *completed* 5-minute bars.

        A 5-minute bucket is complete once the 1-minute bar at bucket_start + 4
        minutes has been received. (Bars are timestamped at the minute open, so
        that 09:34 bar is the final minute of the 09:30-09:35 candle.)
        """
        if session_1m is None or session_1m.empty:
            return pd.DataFrame()

        agg = session_1m.resample("5min", label="left", closed="left").agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        })
        agg = agg.dropna(subset=["open", "high", "low", "close"])
        if agg.empty:
            return agg

        last_ts = pd.Timestamp(session_1m.index.max())
        complete = (agg.index + pd.Timedelta(minutes=4)) <= last_ts
        return agg.loc[complete]

    def _last_completed_5m(
        self,
        symbol: str,
        dt: pd.Timestamp,
        include_bar: Optional[Dict[str, Any]] = None,
        min_label: Optional[pd.Timestamp] = None,
    ) -> Optional[Dict[str, Any]]:
        session = self._session_bars(symbol, dt, include_bar=include_bar)
        bars5 = self._resample_5m(session)
        if bars5.empty:
            return None
        if min_label is not None:
            bars5 = bars5.loc[bars5.index >= min_label]
        if bars5.empty:
            return None
        row = bars5.iloc[-1]
        return {
            "timestamp": pd.Timestamp(bars5.index[-1]),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row["volume"]),
        }

    def _compute_indicators(self, session_1m: pd.DataFrame, symbol: Optional[str] = None):
        """Compute session VWAP, 9 EMA, and 5-minute ATR.

        VWAP and EMA are always current-session only. ATR combines the current
        session's completed 5-minute true ranges with a prior-session seed (see
        ``seed_atr``) so the first trades of the day do not use the opening
        candle's range as a fake ATR(14).
        """
        if session_1m is None or len(session_1m) < 5:
            return None

        typical = (session_1m["high"] + session_1m["low"] + session_1m["close"]) / 3.0
        vol = session_1m["volume"].replace(0, 1)
        vwap = (typical * vol).cumsum() / vol.cumsum()
        vwap_val = float(vwap.iloc[-1])

        ema9_val = float(session_1m["close"].ewm(span=9, adjust=False).mean().iloc[-1])

        bars5 = self._resample_5m(session_1m)
        current_trs: List[float] = []
        if len(bars5) >= 2:
            prev_close = bars5["close"].shift(1)
            tr = pd.concat(
                [
                    bars5["high"] - bars5["low"],
                    (bars5["high"] - prev_close).abs(),
                    (bars5["low"] - prev_close).abs(),
                ],
                axis=1,
            ).max(axis=1)
            current_trs = [float(v) for v in tr.dropna().tolist()]
        elif len(bars5) == 1:
            current_trs = [float(bars5["high"].iloc[-1] - bars5["low"].iloc[-1])]

        if current_trs:
            seed = self.atr_history.get(symbol, []) if symbol else []
            combined = (seed + current_trs)[-14:]
            atr = float(sum(combined) / len(combined))
        else:
            # Fall back to a sqrt(5) expansion of the 1-minute range before the
            # first 5-minute candle completes.
            tr1 = (session_1m["high"] - session_1m["low"]).rolling(14, min_periods=1).mean()
            atr = float(tr1.iloc[-1]) * math.sqrt(5.0)

        # An earnings/news opening candle can produce an ATR that is a large
        # fraction of price. Cap it so the room gate and blow-through backup
        # stay on the same scale as normal sessions.
        last_close = float(session_1m["close"].iloc[-1])
        if last_close > 0:
            atr = min(atr, MAX_ATR_PCT * last_close)

        return vwap_val, ema9_val, max(atr, MIN_ATR)

    def seed_atr(self, symbol: str, bars: List[Dict[str, Any]]):
        """Seed ATR from the prior session's completed 5-minute bars.

        This is deliberately separate from ``_session_bars``: the seed is used
        only for volatility, never for VWAP/EMA or price levels.
        """
        if not bars:
            return
        df = pd.DataFrame(
            [
                {
                    "open": float(b["open"]),
                    "high": float(b["high"]),
                    "low": float(b["low"]),
                    "close": float(b["close"]),
                    "volume": float(b.get("volume", 0.0) or 0.0),
                }
                for b in bars
            ],
            index=pd.DatetimeIndex([pd.Timestamp(b["timestamp"]) for b in bars], name="timestamp"),
        ).sort_index()
        bars5 = self._resample_5m(df)
        if len(bars5) < 2:
            return
        prev_close = bars5["close"].shift(1)
        tr = pd.concat(
            [
                bars5["high"] - bars5["low"],
                (bars5["high"] - prev_close).abs(),
                (bars5["low"] - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        self.atr_history[symbol] = [float(v) for v in tr.dropna().tail(14).tolist()]

    def _relative_volume(
        self,
        symbol: str,
        dt: pd.Timestamp,
        include_bar: Optional[Dict[str, Any]] = None,
    ) -> Optional[float]:
        """Current completed 5m volume divided by the prior baseline.

        The 20-bar baseline must not be dominated by the opening 30-minute
        volume spike. Once at least three post-open bars exist, use only those
        for the baseline; otherwise an ordinary 10:30 confirmation can read
        0.2-0.5x simply because 09:30 traded several times normal volume.
        """
        session = self._session_bars(symbol, dt, include_bar=include_bar)
        bars5 = self._resample_5m(session)
        if len(bars5) < 6:
            return None
        current = float(bars5["volume"].iloc[-1])
        prior = bars5.iloc[-21:-1]
        post_open = prior[prior.index.time >= datetime.time(10, 0)]
        baseline_bars = post_open if len(post_open) >= 3 else prior
        baseline = float(baseline_bars["volume"].mean())
        if baseline <= 0:
            return None
        return current / baseline

    def _index_trend(self, dt: pd.Timestamp) -> int:
        """Return +1/-1 for a QQQ/SPY trend filter, or 0 when unavailable.

        The filter is intentionally passive when the index symbol is not in the
        running universe or does not have enough bars yet.
        """
        for sym in ("QQQ", "SPY"):
            asset = self.assets.get(sym)
            if asset is None or asset.current_date != dt.date():
                continue
            session = self._session_bars(sym, dt)
            if len(session) < 5:
                continue
            ind = self._compute_indicators(session, symbol=sym)
            if ind is None:
                continue
            vwap, ema9, _ = ind
            close = float(session["close"].iloc[-1])
            if close > vwap and close > ema9:
                return 1
            if close < vwap and close < ema9:
                return -1
            return 0
        return 0

    def _option_delta_estimate(self) -> float:
        return OPTION_DELTA_ITM if self.contract_mode.lower() == "itm" else OPTION_DELTA_ATM

    def _size_position(self, asset: AssetState, risk_points: float) -> int:
        """Size by dollar risk, not by a fixed contract count.

        ``risk_budget <= 0`` keeps the old fixed-size behaviour for tests and
        for operators who explicitly want it.
        """
        if self.risk_budget <= 0:
            return max(1, int(self.contracts))
        budget = self.risk_budget
        if asset.max_loss_per_trade > 0:
            budget = min(budget, asset.max_loss_per_trade)
        per_contract = max(1.0, risk_points * 100.0 * self._option_delta_estimate())
        qty = int(math.floor(budget / per_contract))
        if qty < 1:
            self.log_callback(
                f"[{asset.symbol}] NO SIZE: one contract risks "
                f"${per_contract:.2f}, above the ${budget:.2f} budget. "
                f"Skipping the setup."
            )
            return 0
        return min(qty, self.max_contracts)

    def _reseed_atr_from_prior_session(
        self, symbol: str, session_date: datetime.date
    ) -> None:
        """Refresh the ATR seed from the immediately prior session.

        The daemon can run for days. A seed captured at startup must not stay
        frozen while the market's volatility changes; otherwise 1.2 x ATR and
        the room/retest thresholds shrink to unrealistic values and every
        setup expires immediately. ``bars_1m`` retains several sessions, so
        the prior session's completed 5-minute true ranges are available here.
        """
        df = self.bars_1m.get(symbol)
        if df is None or df.empty:
            return

        idx = pd.DatetimeIndex(df.index)
        prior_mask = idx.date < session_date
        if not prior_mask.any():
            return

        prior_dates = pd.Index(idx[prior_mask].date)
        last_prior = prior_dates.max()
        prior = df.loc[idx.date == last_prior]

        minutes = prior.index.hour * 60 + prior.index.minute
        prior = prior.loc[(minutes >= 9 * 60 + 30) & (minutes < 16 * 60)]
        if len(prior) < 2:
            return

        bars5 = self._resample_5m(prior)
        if len(bars5) < 2:
            return

        prev_close = bars5["close"].shift(1)
        tr = pd.concat(
            [
                bars5["high"] - bars5["low"],
                (bars5["high"] - prev_close).abs(),
                (bars5["low"] - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        seed = [float(v) for v in tr.dropna().tail(14).tolist()]
        if not seed:
            return

        self.atr_history[symbol] = seed
        self.log_callback(
            f"[{symbol}] ATR reseeded from {last_prior} "
            f"({len(seed)} 5m TRs)"
        )

    def _start_new_day(self, asset: AssetState, dt: pd.Timestamp):
        session_date = dt.date()
        previous = asset.current_date
        if previous != session_date:
            self._reseed_atr_from_prior_session(asset.symbol, session_date)
        asset.current_date = session_date
        asset.daily_gated = False
        asset.opening_gates_evaluated = False
        asset.daily_trade_count = 0
        asset.traded_levels_today.clear()
        asset.state = StrategyState.IDLE
        asset.setup_type = None
        asset.direction = None
        asset.retest_level_source = "PM"
        asset.confirmation_high = 0.0
        asset.confirmation_low = 0.0
        asset.confirmation_5m_ts = None
        asset.last_continuation_5m_ts = None
        asset.armed_time = None
        asset.armed_bars = 0
        asset.last_5m_ts = None
        asset.last_stop_hold_ts = None
        asset.room_gate_warned = False
        asset.weak_retest_warned = False
        asset.chase_warned = False
        asset.index_trend_warned = False
        asset.confirmation_rel_volume = 0.0
        asset.day_open = 0.0

        # Preserve PMH/PML only when the broker bootstrap already populated
        # today's levels. Otherwise start collecting from the first premarket
        # bar we receive.
        if self.premarket_bootstrapped.get(asset.symbol) != session_date:
            asset.pmh = 0.0
            asset.pml = 0.0
            asset.prior_close = 0.0

        if previous != session_date:
            self.log_callback(f"[{asset.symbol}] Daily reset for {session_date}")

    # ─── Global discipline helpers ───

    def _reset_global_daily_state(self, current_date: datetime.date):
        if self.global_trade_date != current_date:
            self.global_trade_date = current_date
            self.global_trade_count = 0
            self.had_loss_today = False

    def has_active_position(self) -> bool:
        return any(a.state == StrategyState.IN_POSITION for a in self.assets.values())

    def _is_entry_allowed(self, symbol: str) -> bool:
        if self.global_trade_count >= self.GLOBAL_DAILY_MAX_TRADES:
            return False
        if self.had_loss_today:
            return False
        if self.has_active_position():
            return False
        return True

    # ─── Premarket bootstrap ───

    def bootstrap_premarket(
        self,
        symbol: str,
        stock_client=None,
        session_date: Optional[datetime.date] = None,
    ):
        """Fetch true 04:00-09:30 PMH/PML and the prior RTH close.

        This is what prevents the bot from trading intraday morning-range
        levels instead of the actual premarket high/low when it is started
        during the session.
        """
        session_date = session_date or datetime.datetime.now(
            datetime.timezone.utc
        ).astimezone(ZoneInfo(ET_TZ)).date()

        if self.premarket_bootstrapped.get(symbol) == session_date:
            return

        asset = self.assets.get(symbol)
        if not asset:
            return

        client = stock_client or self.stock_client
        if client is None and self.executor is not None:
            client = getattr(self.executor, "stock_data_client", None)
        if client is None and not self.dry_run:
            try:
                from ..data_feed.alpaca_feed import get_alpaca_clients

                client, _ = get_alpaca_clients()
            except Exception:
                client = None

        if client is None:
            self.log_callback(f"[{symbol}] WARNING: No stock client available for premarket bootstrap")
            self.premarket_bootstrapped[symbol] = session_date
            return

        try:
            from zoneinfo import ZoneInfo
            from alpaca.data.requests import StockBarsRequest
            from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
            from alpaca.data.enums import DataFeed

            et = ZoneInfo(ET_TZ)
            start_dt = datetime.datetime.combine(session_date, datetime.time(4, 0), tzinfo=et)
            end_dt = datetime.datetime.combine(session_date, datetime.time(9, 30), tzinfo=et)

            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame(amount=1, unit=TimeFrameUnit.Minute),
                start=start_dt,
                end=end_dt,
                feed=DataFeed.IEX,
            )
            raw = client.get_stock_bars(req).df
            if raw is None or raw.empty:
                self.log_callback(f"[{symbol}] No premarket bars available for bootstrap")
            else:
                if isinstance(raw.index, pd.MultiIndex):
                    raw = raw.reset_index(level=0, drop=True)
                if raw.index.tz is not None:
                    raw.index = raw.index.tz_convert(ET_TZ).tz_localize(None)
                raw = raw.sort_index()

                asset.pmh = float(raw["high"].max())
                asset.pml = float(raw["low"].min())
                self.log_callback(
                    f"[{symbol}] ✅ PREMARKET BOOTSTRAP: PMH=${asset.pmh:.2f} "
                    f"PML=${asset.pml:.2f} Range=${asset.pmh - asset.pml:.2f} "
                    f"({len(raw)} bars)"
                )
        except Exception as e:
            self.log_callback(f"[{symbol}] WARNING: Premarket bootstrap failed: {e}")

        # Prior RTH close for the gap gate. Daily bars are cheap and work even
        # when the daemon was offline for the previous session.
        try:
            from zoneinfo import ZoneInfo
            from alpaca.data.requests import StockBarsRequest
            from alpaca.data.timeframe import TimeFrame
            from alpaca.data.enums import DataFeed

            et = ZoneInfo(ET_TZ)
            prior_start = datetime.datetime.combine(
                session_date - datetime.timedelta(days=10), datetime.time(0, 0), tzinfo=et
            )
            prior_end = datetime.datetime.combine(session_date, datetime.time(0, 0), tzinfo=et)
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Day,
                start=prior_start,
                end=prior_end,
                feed=DataFeed.IEX,
            )
            raw = client.get_stock_bars(req).df
            if raw is not None and not raw.empty:
                if isinstance(raw.index, pd.MultiIndex):
                    raw = raw.reset_index(level=0, drop=True)
                raw = raw.sort_index()
                asset.prior_close = float(raw["close"].iloc[-1])
                self.log_callback(f"[{symbol}] Prior close: ${asset.prior_close:.2f}")
        except Exception as e:
            self.log_callback(f"[{symbol}] WARNING: Prior-close lookup failed: {e}")

        self.premarket_bootstrapped[symbol] = session_date

    # ─── Bar ingestion ───

    def on_new_bar(
        self,
        symbol: str,
        bar: Dict[str, Any],
        warmup: bool = False,
        allow_entries: bool = True,
    ):
        """Handle a completed 1-minute bar.

        ``warmup=True`` is used while seeding history on startup: it rebuilds
        premarket levels, day-open gates, and indicator history without
        generating historical entries or exits.

        ``allow_entries=False`` still manages an open position (so a delayed
        bar can trigger a stop) but suppresses new entries on stale bars.
        """
        asset = self.assets.get(symbol)
        if asset is None:
            return

        bar = _normalize_bar(bar)
        dt = bar["timestamp"]
        current_date = dt.date()

        if asset.current_date != current_date:
            self._start_new_day(asset, dt)
        self._reset_global_daily_state(current_date)

        self._append_bar(symbol, bar)

        # Premarket level formation
        if _is_premarket(dt):
            asset.pmh = max(asset.pmh, bar["high"]) if asset.pmh > 0 else bar["high"]
            asset.pml = min(asset.pml, bar["low"]) if asset.pml > 0 else bar["low"]
            return

        if not _is_rth(dt):
            return

        # Evaluate the 09:30 gates exactly once, bootstrapping first if needed.
        if not asset.opening_gates_evaluated:
            if self.premarket_bootstrapped.get(symbol) != current_date:
                self.bootstrap_premarket(symbol, self.stock_client, current_date)
            self._evaluate_open_gates(asset, bar)

        if asset.daily_gated:
            return

        session = self._session_bars(symbol, dt, include_bar=bar)
        indicators = self._compute_indicators(session, symbol=asset.symbol)
        if indicators is None:
            return
        vwap_val, ema9_val, atr5m = indicators

        if asset.state == StrategyState.IN_POSITION:
            if not warmup:
                self._manage_position(asset, bar, vwap_val, ema9_val, atr5m)
            return

        if warmup:
            return

        # The bar is timestamped at its open, so use the bar's *end* time:
        # the 09:44 bar closes at 09:45 and the 10:59 bar closes at 11:00.
        bar_end_time = (dt + pd.Timedelta(minutes=1)).time()

        # Do not leave a stale ARMED state in the status monitor after the
        # entry window closes. It can no longer produce an entry, and showing
        # ARMED_B at 11:24 makes it look like the daemon is stuck.
        if (
            bar_end_time > datetime.time(11, 0)
            and asset.state in (StrategyState.ARMED_A, StrategyState.ARMED_B)
        ):
            self.log_callback(
                f"[{asset.symbol}] Setup expired at 11:00 entry-window close "
                f"(no retest)"
            )
            asset.state = StrategyState.IDLE
            asset.setup_type = None
            asset.direction = None
            asset.room_gate_warned = False
            return

        if not allow_entries:
            return

        # Hard flatten already happens in management; no new entries after
        # 15:30. The entry window defaults to 09:45-11:00 ET (configurable).
        if bar_end_time >= datetime.time(15, 30):
            return
        if not (self.entry_start_time <= bar_end_time <= datetime.time(11, 0)):
            return
        if asset.daily_trade_count >= 2:
            return
        if not self._is_entry_allowed(symbol):
            return

        bar5 = self._last_completed_5m(symbol, dt, include_bar=bar)
        if bar5 is None:
            return

        if asset.state == StrategyState.IDLE:
            # Only evaluate a given completed 5-minute candle once.
            if asset.last_5m_ts is not None and asset.last_5m_ts == bar5["timestamp"]:
                return
            asset.last_5m_ts = bar5["timestamp"]
            self._check_confirmation(asset, bar5, vwap_val, ema9_val, atr5m, dt)
        elif asset.state in (StrategyState.ARMED_A, StrategyState.ARMED_B):
            self._check_retest_and_entry(asset, bar, vwap_val, atr5m)

    def _evaluate_open_gates(self, asset: AssetState, bar: Dict[str, Any]):
        asset.opening_gates_evaluated = True
        asset.day_open = float(bar["open"])

        if asset.pmh <= 0 or asset.pml <= 0:
            asset.daily_gated = True
            self.log_callback(
                f"[{asset.symbol}] GATE: No premarket levels available. Day skipped."
            )
            return

        pm_range = asset.pmh - asset.pml
        if pm_range < 0.50:
            asset.daily_gated = True
            self.log_callback(
                f"[{asset.symbol}] GATE: Premarket range too small "
                f"(${pm_range:.2f} < $0.50). Day skipped."
            )
            return

        if asset.prior_close > 0 and self.max_gap_pct > 0:
            gap_pct = abs(asset.day_open - asset.prior_close) / asset.prior_close
            if gap_pct > self.max_gap_pct:
                asset.daily_gated = True
                self.log_callback(
                    f"[{asset.symbol}] GATE: Gap too large "
                    f"({gap_pct * 100:.2f}% > {self.max_gap_pct * 100:.1f}%). Day skipped."
                )
                return

        asset.daily_gated = False

    # ─── Setup confirmation (completed 5-minute close) ───

    def _near_retest_level(
        self,
        asset: AssetState,
        bar5: Dict[str, Any],
        close5: float,
        vwap: float,
        ema9_1m: float,
        atr: float,
        bar_time: pd.Timestamp,
        is_long: bool,
    ) -> Optional[tuple]:
        """Pick a nearer trend support when the confirmation is already extended.

        The original setup waits for a retest of the premarket level. On a
        gap-and-go day the 5-minute close can be several ATR beyond that level,
        so the premarket retest may never arrive. In that case, use the nearest
        structural support between the premarket level and the confirmation
        close: session VWAP, the 1-minute or 5-minute 9 EMA, or the
        opening-range high/low.
        The entry still requires a wick retest of that level, the same
        penetration cap, a close back on the breakout side, and the thesis stop
        at ``level ± 0.05``.
        """
        if not self.enable_near_retest:
            return None

        original = asset.pmh if is_long else asset.pml
        extension = (close5 - original) if is_long else (original - close5)
        if extension < self.near_retest_trigger_atr * atr:
            return None

        session = self._session_bars(asset.symbol, bar_time)
        bars5 = self._resample_5m(session)
        if bars5.empty:
            return None
        bars5 = bars5.loc[bars5.index <= pd.Timestamp(bar5["timestamp"])]
        if bars5.empty:
            return None

        ema9_5m = float(bars5["close"].ewm(span=9, adjust=False).mean().iloc[-1])
        opening_level = float(
            bars5.iloc[0]["high"] if is_long else bars5.iloc[0]["low"]
        )

        candidates = []
        if is_long:
            for source, level in (
                ("VWAP", vwap),
                ("EMA9_1M", ema9_1m),
                ("EMA9_5M", ema9_5m),
                ("ORH", opening_level),
            ):
                if original + 1e-9 < level < close5 - 1e-9:
                    candidates.append((source, level))
            if not candidates:
                return None
            return max(candidates, key=lambda item: item[1])

        for source, level in (
            ("VWAP", vwap),
            ("EMA9_1M", ema9_1m),
            ("EMA9_5M", ema9_5m),
            ("ORL", opening_level),
        ):
            if close5 + 1e-9 < level < original - 1e-9:
                candidates.append((source, level))
        if not candidates:
            return None
        return min(candidates, key=lambda item: item[1])

    def _check_confirmation(
        self,
        asset: AssetState,
        bar5: Dict[str, Any],
        vwap: float,
        ema9: float,
        atr: float,
        bar_time: pd.Timestamp,
    ):
        buffer = max(0.02, 0.10 * atr)
        close5 = bar5["close"]

        # Relative-volume filter: the confirmation candle must be backed by
        # more activity than the recent average. Skipped until enough 5m bars
        # exist, so the first trades are not blocked by a missing baseline.
        rel_vol = self._relative_volume(asset.symbol, bar_time)
        if (
            self.min_relative_volume > 0
            and rel_vol is not None
            and rel_vol < self.min_relative_volume
        ):
            self.log_callback(
                f"[{asset.symbol}] CONFIRMATION SKIPPED: relative volume "
                f"{rel_vol:.2f}x < {self.min_relative_volume:.2f}x"
            )
            return

        # Index trend filter: do not fight QQQ/SPY. The index symbol itself is
        # exempt, and the filter is passive when the index is unavailable.
        trend = 0 if asset.symbol in ("QQQ", "SPY") else self._index_trend(bar_time)

        # LONG confirmation
        if close5 > asset.pmh + buffer:
            if self.require_index_trend and trend < 0:
                if not asset.index_trend_warned:
                    asset.index_trend_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] LONG skipped: QQQ/SPY trend is bearish"
                    )
                return
            if asset.direction_filter == "short_only":
                return
            if close5 < vwap or close5 < ema9:
                return

            level_key = ("LONG", round(asset.pmh, 1))
            if level_key in asset.traded_levels_today:
                return

            asset.direction = TradeDirection.LONG
            asset.confirmation_price = close5
            asset.confirmation_high = float(bar5["high"])
            asset.confirmation_low = float(bar5["low"])
            asset.confirmation_5m_ts = bar5["timestamp"]
            asset.last_continuation_5m_ts = None
            asset.max_extension = max(bar5["high"], close5)
            asset.min_extension = bar5["low"]
            asset.armed_time = _normalize_timestamp(bar_time).to_pydatetime()
            asset.armed_bars = 0
            asset.room_gate_warned = False
            asset.weak_retest_warned = False
            asset.chase_warned = False
            asset.index_trend_warned = False
            asset.confirmation_rel_volume = rel_vol or 0.0

            asset.retest_level_source = "PM"
            near = self._near_retest_level(
                asset, bar5, close5, vwap, ema9, atr, bar_time, is_long=True
            )
            if near is not None:
                source, level = near
                asset.is_confluence_a_plus = False
                asset.retest_level = level
                asset.retest_level_source = source
                if source == "VWAP" and asset.enable_type_b:
                    asset.setup_type = SetupType.TYPE_B
                    asset.state = StrategyState.ARMED_B
                else:
                    asset.setup_type = SetupType.TYPE_A
                    asset.state = StrategyState.ARMED_A
            else:
                vwap_diff = abs(vwap - asset.pmh)
                if vwap_diff <= 0.20:
                    asset.is_confluence_a_plus = True
                    asset.setup_type = SetupType.TYPE_A
                    asset.retest_level = asset.pmh
                    asset.state = StrategyState.ARMED_A
                elif vwap > asset.pmh and asset.enable_type_b:
                    asset.is_confluence_a_plus = False
                    asset.setup_type = SetupType.TYPE_B
                    asset.retest_level = vwap  # frozen at confirmation
                    asset.state = StrategyState.ARMED_B
                elif not asset.require_confluence_a:
                    asset.is_confluence_a_plus = False
                    asset.setup_type = SetupType.TYPE_A
                    asset.retest_level = asset.pmh
                    asset.state = StrategyState.ARMED_A
                else:
                    return

            source_note = (
                ""
                if asset.retest_level_source == "PM"
                else f" [near {asset.retest_level_source}]"
            )
            self.log_callback(
                f"[{asset.symbol}] ARMED {asset.direction.value} "
                f"({asset.setup_type.value}) at level ${asset.retest_level:.2f} "
                f"(5m close ${close5:.2f}){source_note}"
            )

        # SHORT confirmation
        elif close5 < asset.pml - buffer:
            if self.require_index_trend and trend > 0:
                if not asset.index_trend_warned:
                    asset.index_trend_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] SHORT skipped: QQQ/SPY trend is bullish"
                    )
                return
            if asset.direction_filter == "long_only":
                return
            if close5 > vwap or close5 > ema9:
                return

            level_key = ("SHORT", round(asset.pml, 1))
            if level_key in asset.traded_levels_today:
                return

            asset.direction = TradeDirection.SHORT
            asset.confirmation_price = close5
            asset.confirmation_high = float(bar5["high"])
            asset.confirmation_low = float(bar5["low"])
            asset.confirmation_5m_ts = bar5["timestamp"]
            asset.last_continuation_5m_ts = None
            asset.min_extension = min(bar5["low"], close5)
            asset.max_extension = bar5["high"]
            asset.armed_time = _normalize_timestamp(bar_time).to_pydatetime()
            asset.armed_bars = 0
            asset.room_gate_warned = False
            asset.weak_retest_warned = False
            asset.chase_warned = False
            asset.index_trend_warned = False
            asset.confirmation_rel_volume = rel_vol or 0.0

            asset.retest_level_source = "PM"
            near = self._near_retest_level(
                asset, bar5, close5, vwap, ema9, atr, bar_time, is_long=False
            )
            if near is not None:
                source, level = near
                asset.is_confluence_a_plus = False
                asset.retest_level = level
                asset.retest_level_source = source
                if source == "VWAP" and asset.enable_type_b:
                    asset.setup_type = SetupType.TYPE_B
                    asset.state = StrategyState.ARMED_B
                else:
                    asset.setup_type = SetupType.TYPE_A
                    asset.state = StrategyState.ARMED_A
            else:
                vwap_diff = abs(vwap - asset.pml)
                if vwap_diff <= 0.20:
                    asset.is_confluence_a_plus = True
                    asset.setup_type = SetupType.TYPE_A
                    asset.retest_level = asset.pml
                    asset.state = StrategyState.ARMED_A
                elif vwap < asset.pml and asset.enable_type_b:
                    asset.is_confluence_a_plus = False
                    asset.setup_type = SetupType.TYPE_B
                    asset.retest_level = vwap  # frozen at confirmation
                    asset.state = StrategyState.ARMED_B
                elif not asset.require_confluence_a:
                    asset.is_confluence_a_plus = False
                    asset.setup_type = SetupType.TYPE_A
                    asset.retest_level = asset.pml
                    asset.state = StrategyState.ARMED_A
                else:
                    return

            source_note = (
                ""
                if asset.retest_level_source == "PM"
                else f" [near {asset.retest_level_source}]"
            )
            self.log_callback(
                f"[{asset.symbol}] ARMED {asset.direction.value} "
                f"({asset.setup_type.value}) at level ${asset.retest_level:.2f} "
                f"(5m close ${close5:.2f}){source_note}"
            )

    # ─── Retest and entry ───

    def _retest_quality_ok(
        self,
        asset: AssetState,
        bar: Dict[str, Any],
        level: float,
        atr: float,
        is_long: bool,
    ) -> bool:
        """Apply the rejection-buffer, candle-quality, and no-chase filters."""
        low = float(bar["low"])
        high = float(bar["high"])
        close = float(bar["close"])

        # A close 3-5 cents beyond the level is noise, not a rejection. Require
        # a real close back on the breakout side.
        buffer = REJECTION_BUFFER_ATR * atr
        distance_beyond = (close - level) if is_long else (level - close)
        if distance_beyond < buffer:
            if not asset.weak_retest_warned:
                asset.weak_retest_warned = True
                self.log_callback(
                    f"[{asset.symbol}] WEAK RETEST: close ${close:.2f} is only "
                    f"${max(0.0, distance_beyond):.2f} beyond ${level:.2f} "
                    f"(need ${buffer:.2f} = {REJECTION_BUFFER_ATR:.2f} x ATR)"
                )
            return False

        if self.require_rejection_candle:
            candle_range = high - low
            if candle_range <= 0:
                return False
            if candle_range > MAX_RETEST_RANGE_ATR * atr:
                if not asset.weak_retest_warned:
                    asset.weak_retest_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] WEAK RETEST: candle range "
                        f"${candle_range:.2f} > {MAX_RETEST_RANGE_ATR:.1f} x ATR "
                        f"${atr:.2f}"
                    )
                return False
            close_pos = (close - low) / candle_range
            if is_long and close_pos < REJECTION_CLOSE_FRACTION:
                if not asset.weak_retest_warned:
                    asset.weak_retest_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] WEAK RETEST: close is in the bottom "
                        f"{close_pos * 100:.0f}% of the candle"
                    )
                return False
            if not is_long and close_pos > (1.0 - REJECTION_CLOSE_FRACTION):
                if not asset.weak_retest_warned:
                    asset.weak_retest_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] WEAK RETEST: close is in the top "
                        f"{close_pos * 100:.0f}% of the candle"
                    )
                return False

        # Do not chase an entry that has already run away from the level.
        if self.max_entry_distance_atr > 0 and distance_beyond > self.max_entry_distance_atr * atr:
            if not asset.chase_warned:
                asset.chase_warned = True
                self.log_callback(
                    f"[{asset.symbol}] ENTRY SKIPPED: close is "
                    f"${distance_beyond:.2f} beyond ${level:.2f} "
                    f"(> {self.max_entry_distance_atr:.2f} x ATR); no chasing"
                )
            return False

        return True

    def _check_continuation_entry(
        self,
        asset: AssetState,
        bar5: Optional[Dict[str, Any]],
        bar_time: datetime.datetime,
        atr: float,
    ) -> bool:
        """Enter a continuation after a 5m close holds beyond the signal bar.

        This is the trend-day fallback. The original setup waits for a retest
        of a level; on a gap-and-go day that retest may never come. Once the
        confirmation 5m candle is complete, a later completed 5m close beyond
        that candle's high (long) / low (short) is accepted as continuation.
        The stop is the tighter of the confirmation candle's low/high ± $0.05
        and a ``continuation_stop_atr`` volatility stop. T1 moves beyond the
        session HOD/LOD by half the premarket range, so the target is not the
        high that the entry is already sitting under.
        """
        if not self.enable_continuation or bar5 is None:
            return False
        if asset.confirmation_5m_ts is None:
            return False
        if bar5["timestamp"] <= asset.confirmation_5m_ts:
            return False
        if asset.last_continuation_5m_ts == bar5["timestamp"]:
            return False

        asset.last_continuation_5m_ts = bar5["timestamp"]
        is_long = asset.direction == TradeDirection.LONG
        trigger = asset.confirmation_high if is_long else asset.confirmation_low
        if trigger <= 0:
            return False

        close = float(bar5["close"])
        distance = (close - trigger) if is_long else (trigger - close)
        if distance <= 1e-9:
            return False

        if (
            self.max_continuation_entry_atr > 0
            and distance > self.max_continuation_entry_atr * atr
        ):
            if not asset.chase_warned:
                asset.chase_warned = True
                side = "high" if is_long else "low"
                self.log_callback(
                    f"[{asset.symbol}] CONTINUATION SKIPPED: 5m close "
                    f"${close:.2f} is ${distance:.2f} beyond confirmation "
                    f"{side} ${trigger:.2f} "
                    f"(> {self.max_continuation_entry_atr:.2f} x ATR); no chasing"
                )
            return False

        if self.require_index_trend and asset.symbol not in ("QQQ", "SPY"):
            trend = self._index_trend(pd.Timestamp(bar_time))
            if (is_long and trend < 0) or (not is_long and trend > 0):
                if not asset.index_trend_warned:
                    asset.index_trend_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] CONTINUATION SKIPPED: QQQ/SPY "
                        f"trend is against the continuation"
                    )
                return False

        if is_long:
            asset.max_extension = max(asset.max_extension, float(bar5["high"]))
            level = asset.confirmation_low
        else:
            asset.min_extension = min(asset.min_extension, float(bar5["low"]))
            level = asset.confirmation_high

        asset.setup_type = SetupType.TYPE_C
        asset.retest_level_source = "CONT"
        side = "above" if is_long else "below"
        trigger_side = "high" if is_long else "low"
        self.log_callback(
            f"[{asset.symbol}] CONTINUATION {asset.direction.value}: 5m close "
            f"${close:.2f} {side} confirmation {trigger_side} ${trigger:.2f} "
            f"({distance / atr:.2f}x ATR); volatility stop "
            f"{self.continuation_stop_atr:.2f}x ATR"
        )
        return self._execute_entry(
            asset,
            fill_price=close,
            level=level,
            bar_time=bar_time,
            atr=atr,
            retest_bar=bar5,
            continuation=True,
        )

    def _check_retest_and_entry(
        self,
        asset: AssetState,
        bar: Dict[str, Any],
        vwap: float,
        atr: float,
    ):
        asset.armed_bars += 1
        bar_ts = _normalize_timestamp(bar["timestamp"])
        bar_dt = bar_ts.to_pydatetime()

        if asset.armed_time is None:
            asset.armed_time = bar_dt
        elapsed_min = (bar_dt - asset.armed_time).total_seconds() / 60.0
        if elapsed_min > MAX_RETEST_MINUTES:
            self.log_callback(
                f"[{asset.symbol}] Setup expired after {elapsed_min:.0f} minutes without a retest"
            )
            asset.state = StrategyState.IDLE
            asset.setup_type = None
            asset.direction = None
            asset.room_gate_warned = False
            return

        # Trend-day fallback: if the completed 5m bar did not touch the retest
        # level, accept a continuation close beyond the confirmation candle.
        # A bar that touched the level always goes through the normal retest
        # rules first, so the retest remains the preferred entry.
        bar5 = self._last_completed_5m(
            asset.symbol, bar_ts, include_bar=bar
        )
        if bar5 is not None:
            level = asset.retest_level
            if asset.direction == TradeDirection.LONG:
                touched = bar5["low"] <= level + 1e-9
            else:
                touched = bar5["high"] >= level - 1e-9
            if not touched:
                self._check_continuation_entry(asset, bar5, bar_dt, atr)
                if asset.state not in (
                    StrategyState.ARMED_A,
                    StrategyState.ARMED_B,
                ):
                    return

        tolerance = max(0.03, 0.15 * atr)
        max_penetration = min(tolerance, PENETRATION_CAP)
        # Type B retests VWAP, which moves during the session. Use the live
        # VWAP *at the touch* and freeze it at entry; Type A uses the fixed
        # premarket level.
        if asset.setup_type == SetupType.TYPE_B:
            asset.retest_level = vwap
        level = asset.retest_level
        low = bar["low"]
        high = bar["high"]
        close = bar["close"]

        if asset.direction == TradeDirection.LONG:
            asset.max_extension = max(asset.max_extension, high)

            # The extension budget starts at the confirmation close, not at the
            # level. A 5-minute breakout candle can already close several ATR
            # beyond a premarket level; using the level as the anchor made the
            # setup expire on the very next bar before a retest was possible.
            # Entry is still only at the level, so this does not allow chasing.
            extension_anchor = (
                asset.confirmation_price if asset.confirmation_price > 0 else level
            )
            # When continuation is enabled, give the setup until the next
            # completed 5m bar before the extension timeout can cancel it.
            # Otherwise a fast trend can expire the setup on a 1m bar before
            # the continuation close is ever evaluated.
            new_5m_ready = (
                bar5 is not None
                and asset.confirmation_5m_ts is not None
                and bar5["timestamp"] > asset.confirmation_5m_ts
            )
            defer_extension = self.enable_continuation and not new_5m_ready
            if (
                not defer_extension
                and (asset.max_extension - extension_anchor)
                >= MAX_EXTENSION_ATR * atr
            ):
                self.log_callback(
                    f"[{asset.symbol}] Setup expired: price extended "
                    f"${asset.max_extension - extension_anchor:.2f} beyond "
                    f"confirmation ${extension_anchor:.2f} without a retest "
                    f"(level ${level:.2f})"
                )
                asset.state = StrategyState.IDLE
                asset.setup_type = None
                asset.direction = None
                asset.room_gate_warned = False
                return

            # Room to the target must still exist.
            if (asset.max_extension - close) < MIN_ROOM_TO_TARGET_ATR * atr:
                if not asset.room_gate_warned:
                    asset.room_gate_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] WAITING for room: HOD ${asset.max_extension:.2f} "
                        f"is only ${asset.max_extension - close:.2f} above close ${close:.2f} "
                        f"(need ${MIN_ROOM_TO_TARGET_ATR * atr:.2f} = "
                        f"{MIN_ROOM_TO_TARGET_ATR:.1f} x ATR ${atr:.2f}); no entry while cramped"
                    )
                return

            # FIX: a retest requires the wick to actually reach the level.
            # (level - low) alone also matched bars whose low stayed above it.
            penetration = level - low
            touched = low <= level + 1e-9

            # R3: a wick that penetrates too far through the level means the
            # level is failing, not holding. Void the setup instead of keeping
            # it armed until the 60-minute timeout.
            if touched and penetration > max_penetration:
                self.log_callback(
                    f"[{asset.symbol}] RETEST FAILED: penetration "
                    f"${penetration:.2f} > cap ${max_penetration:.2f}; "
                    f"level ${level:.2f} failed"
                )
                asset.state = StrategyState.IDLE
                asset.setup_type = None
                asset.direction = None
                asset.room_gate_warned = False
                return

            if (
                touched
                and 0.0 <= penetration <= max_penetration
                and self._retest_quality_ok(asset, bar, level, atr, is_long=True)
            ):
                # Only consult the index trend once a valid retest actually
                # exists. Checking it first produced misleading "ENTRY SKIPPED:
                # trend" lines on bars that never touched the level.
                if (
                    self.require_index_trend
                    and asset.symbol not in ("QQQ", "SPY")
                    and self._index_trend(bar_ts) < 0
                ):
                    if not asset.index_trend_warned:
                        asset.index_trend_warned = True
                        self.log_callback(
                            f"[{asset.symbol}] ENTRY SKIPPED: QQQ/SPY trend turned bearish"
                        )
                    return

                self._execute_entry(
                    asset,
                    fill_price=close,
                    level=level,
                    bar_time=bar_dt,
                    atr=atr,
                    retest_bar=bar,
                )

        elif asset.direction == TradeDirection.SHORT:
            asset.min_extension = min(asset.min_extension, low)

            extension_anchor = (
                asset.confirmation_price if asset.confirmation_price > 0 else level
            )
            # Mirror the long side: with continuation enabled, a fast
            # breakdown must not expire the setup on a 1m bar before the next
            # completed 5m bar can be evaluated for continuation.
            new_5m_ready = (
                bar5 is not None
                and asset.confirmation_5m_ts is not None
                and bar5["timestamp"] > asset.confirmation_5m_ts
            )
            defer_extension = self.enable_continuation and not new_5m_ready
            if (
                not defer_extension
                and (extension_anchor - asset.min_extension)
                >= MAX_EXTENSION_ATR * atr
            ):
                self.log_callback(
                    f"[{asset.symbol}] Setup expired: price extended "
                    f"${extension_anchor - asset.min_extension:.2f} beyond "
                    f"confirmation ${extension_anchor:.2f} without a retest "
                    f"(level ${level:.2f})"
                )
                asset.state = StrategyState.IDLE
                asset.setup_type = None
                asset.direction = None
                asset.room_gate_warned = False
                return

            if (close - asset.min_extension) < MIN_ROOM_TO_TARGET_ATR * atr:
                if not asset.room_gate_warned:
                    asset.room_gate_warned = True
                    self.log_callback(
                        f"[{asset.symbol}] WAITING for room: LOD ${asset.min_extension:.2f} "
                        f"is only ${close - asset.min_extension:.2f} below close ${close:.2f} "
                        f"(need ${MIN_ROOM_TO_TARGET_ATR * atr:.2f} = "
                        f"{MIN_ROOM_TO_TARGET_ATR:.1f} x ATR ${atr:.2f}); no entry while cramped"
                    )
                return

            penetration = high - level
            touched = high >= level - 1e-9

            if touched and penetration > max_penetration:
                self.log_callback(
                    f"[{asset.symbol}] RETEST FAILED: penetration "
                    f"${penetration:.2f} > cap ${max_penetration:.2f}; "
                    f"level ${level:.2f} failed"
                )
                asset.state = StrategyState.IDLE
                asset.setup_type = None
                asset.direction = None
                asset.room_gate_warned = False
                return

            if (
                touched
                and 0.0 <= penetration <= max_penetration
                and self._retest_quality_ok(asset, bar, level, atr, is_long=False)
            ):
                if (
                    self.require_index_trend
                    and asset.symbol not in ("QQQ", "SPY")
                    and self._index_trend(bar_ts) > 0
                ):
                    if not asset.index_trend_warned:
                        asset.index_trend_warned = True
                        self.log_callback(
                            f"[{asset.symbol}] ENTRY SKIPPED: QQQ/SPY trend turned bullish"
                        )
                    return

                self._execute_entry(
                    asset,
                    fill_price=close,
                    level=level,
                    bar_time=bar_dt,
                    atr=atr,
                    retest_bar=bar,
                )

    # ─── Entry execution ───

    def _execute_entry(
        self,
        asset: AssetState,
        fill_price: float,
        level: float,
        bar_time: datetime.datetime,
        atr: float = 0.0,
        retest_bar: Optional[Dict[str, Any]] = None,
        continuation: bool = False,
    ) -> bool:
        is_long = asset.direction != TradeDirection.SHORT
        if asset.direction is None:
            # Direct/test entry without an armed direction: infer from price
            # relative to the retest level.
            is_long = fill_price >= level
            asset.direction = TradeDirection.LONG if is_long else TradeDirection.SHORT
        pm_range = max(0.50, asset.pmh - asset.pml)
        contract_type = "CALL" if is_long else "PUT"
        if continuation:
            retest_label = SetupType.TYPE_C.value
        else:
            retest_label = (
                "A_PLUS_CONFLUENCE"
                if asset.is_confluence_a_plus
                else (asset.setup_type.value if asset.setup_type else "TYPE_A")
            )
            if asset.retest_level_source != "PM":
                retest_label = f"{retest_label}_{asset.retest_level_source}"
        retest_low = float(retest_bar["low"]) if retest_bar else float(fill_price)
        retest_high = float(retest_bar["high"]) if retest_bar else float(fill_price)

        # Thesis stop: level -/+ $0.05. The continuation setup uses the tighter
        # of that structural stop and a volatility stop, because a large 5m
        # signal candle would otherwise put the stop several ATR away and make
        # every target fail the 1.5R check.
        if is_long:
            structural_stop = (
                round(level - STOP_BUFFER, 2) if level > 0 else None
            )
            vol_stop = (
                round(fill_price - self.continuation_stop_atr * atr, 2)
                if continuation and atr > 0
                else None
            )
            if continuation and vol_stop is not None:
                stop_price = max(
                    [stop for stop in (structural_stop, vol_stop) if stop is not None]
                )
                if stop_price >= fill_price:
                    stop_price = vol_stop
            else:
                stop_price = structural_stop if structural_stop is not None else vol_stop
            if stop_price is None or stop_price >= fill_price:
                stop_price = round(fill_price - max(0.5 * atr, 0.20), 2)
            target_t1 = max(asset.max_extension, fill_price)
            if continuation:
                target_t1 = asset.max_extension + 0.5 * pm_range
        else:
            structural_stop = (
                round(level + STOP_BUFFER, 2) if level > 0 else None
            )
            vol_stop = (
                round(fill_price + self.continuation_stop_atr * atr, 2)
                if continuation and atr > 0
                else None
            )
            if continuation and vol_stop is not None:
                stop_price = min(
                    [stop for stop in (structural_stop, vol_stop) if stop is not None]
                )
                if stop_price <= fill_price:
                    stop_price = vol_stop
            else:
                stop_price = structural_stop if structural_stop is not None else vol_stop
            if stop_price is None or stop_price <= fill_price:
                stop_price = round(fill_price + max(0.5 * atr, 0.20), 2)
            target_t1 = min(
                asset.min_extension if asset.min_extension > 0 else fill_price,
                fill_price,
            )
            if continuation:
                base = asset.min_extension if asset.min_extension > 0 else fill_price
                target_t1 = base - 0.5 * pm_range

        # Real risk unit. It is always at least 0.25 beyond the thesis stop so
        # the 5m-close / wick rules remain the primary exit; the hard stop is
        # the capital-protection backstop that caps gap and spread overshoot.
        stop_distance = abs(fill_price - stop_price)
        risk_points = max(
            self.hard_stop_atr * atr,
            stop_distance + HARD_STOP_WICK_BUFFER,
            MIN_RISK_POINTS,
        )
        hard_stop_price = (
            round(fill_price - risk_points, 2)
            if is_long
            else round(fill_price + risk_points, 2)
        )

        # Continuation entries start near the HOD/LOD, so the measured
        # HOD + 0.5 x premarket-range target can be closer than 1.5R. Keep the
        # measured target when it already pays, otherwise extend T1 to the
        # minimum 1.5R distance. This is a target extension, not a looser
        # retest or stop rule.
        if continuation and self.min_t1_r > 0:
            min_t1_distance = self.min_t1_r * risk_points
            if is_long:
                target_t1 = max(target_t1, fill_price + min_t1_distance)
            else:
                target_t1 = min(target_t1, fill_price - min_t1_distance)

        # T1 must pay for the risk. If the session HOD/LOD is closer than
        # min_t1_r x R, the trade has no positive geometry; skip it.
        t1_distance = abs(target_t1 - fill_price)
        if self.min_t1_r > 0 and t1_distance < self.min_t1_r * risk_points:
            self.log_callback(
                f"[{asset.symbol}] ENTRY SKIPPED: T1 ${target_t1:.2f} is only "
                f"{t1_distance / risk_points:.2f}R from entry "
                f"(need {self.min_t1_r:.2f}R; R=${risk_points:.2f})"
            )
            asset.state = StrategyState.IDLE
            asset.setup_type = None
            asset.direction = None
            asset.room_gate_warned = False
            return False

        # T2: keep the spec's 0.5 x premarket-range extension when it already
        # sits in a sane 2-3R band; otherwise clamp it into that band.
        spec_t2 = target_t1 + (0.5 * pm_range if is_long else -0.5 * pm_range)
        t2_distance = abs(spec_t2 - fill_price)
        if self.t2_min_r > 0:
            t2_distance = max(t2_distance, self.t2_min_r * risk_points)
        if self.t2_max_r > 0:
            t2_distance = min(t2_distance, self.t2_max_r * risk_points)
        target_t2 = fill_price + (t2_distance if is_long else -t2_distance)
        # T2 must lie beyond T1. When T1 was extended past the 2-3R band
        # (continuation T1 floor / large HOD), the clamp put T2 *inside* T1,
        # so the runner exited at T2 on the same bar T1 printed.
        min_t2_gap = 0.5 * risk_points
        if is_long and target_t2 < target_t1 + min_t2_gap:
            target_t2 = target_t1 + min_t2_gap
        elif not is_long and target_t2 > target_t1 - min_t2_gap:
            target_t2 = target_t1 - min_t2_gap

        if continuation and is_long:
            entry_reason = (
                f"Confirmed {retest_label} LONG continuation: 5m close "
                f"${fill_price:.2f} held above confirmation high "
                f"${asset.confirmation_high:.2f} (structural stop ${level:.2f}, "
                f"volatility stop {self.continuation_stop_atr:.2f}x ATR)"
            )
        elif continuation:
            entry_reason = (
                f"Confirmed {retest_label} SHORT continuation: 5m close "
                f"${fill_price:.2f} held below confirmation low "
                f"${asset.confirmation_low:.2f} (structural stop ${level:.2f}, "
                f"volatility stop {self.continuation_stop_atr:.2f}x ATR)"
            )
        elif is_long:
            entry_reason = (
                f"Confirmed {retest_label} LONG breakout retest holding above ${level:.2f} "
                f"(confirmation at ${asset.confirmation_price:.2f}, retest candle "
                f"low at ${retest_low:.2f})"
            )
        else:
            entry_reason = (
                f"Confirmed {retest_label} SHORT breakdown retest rejecting below ${level:.2f} "
                f"(confirmation at ${asset.confirmation_price:.2f}, retest candle "
                f"high at ${retest_high:.2f})"
            )

        # Default estimated option price (~1.5% of underlying for deep ITM)
        est_option_price = max(1.0, round(fill_price * 0.015, 2))
        contract_symbol = f"{asset.symbol}_{contract_type}_SIM"
        trade_contracts = self._size_position(asset, risk_points)
        if trade_contracts <= 0:
            self.log_callback(
                f"[{asset.symbol}] ENTRY SKIPPED: risk unit "
                f"${risk_points:.2f} is too wide for the risk budget."
            )
            asset.state = StrategyState.IDLE
            asset.setup_type = None
            asset.direction = None
            asset.room_gate_warned = False
            return False

        if not self.dry_run and self.executor:
            contract = self.executor.find_best_option_contract(
                underlying=asset.symbol,
                direction=asset.direction.value,
                current_price=fill_price,
                contract_mode=self.contract_mode,
            )
            if not contract:
                self.log_callback(
                    f"[!] Could not find an active, liquid option contract for "
                    f"{asset.symbol}. Entry aborted."
                )
                asset.state = StrategyState.IDLE
                return False

            contract_symbol = contract
            order_res = self.executor.buy_to_open(
                contract_symbol=contract, qty=trade_contracts
            )
            if not order_res.get("success", False):
                self.log_callback(
                    f"[!] Broker buy order not filled for {asset.symbol}: "
                    f"{order_res.get('error') or order_res.get('status')}. Entry aborted."
                )
                asset.state = StrategyState.IDLE
                return False

            filled_qty = int(order_res.get("filled_qty") or 0)
            if filled_qty <= 0:
                self.log_callback(
                    f"[!] Broker reported success but no fill for {asset.symbol}. Entry aborted."
                )
                asset.state = StrategyState.IDLE
                return False

            trade_contracts = filled_qty
            filled_price = order_res.get("filled_avg_price")
            if filled_price:
                est_option_price = float(filled_price)
            else:
                quote_price = self.executor.get_latest_option_price(contract)
                if quote_price:
                    est_option_price = float(quote_price)

            # NOTE: ``filled_price`` here is the option premium, not the
            # underlying. Never re-anchor the underlying hard stop to it.
            # The risk unit stays anchored to the signal close, which is the
            # only underlying price this engine actually observed.
        else:
            asset.contract_symbol = contract_symbol

        planned_risk_dollars = (
            risk_points * 100.0 * self._option_delta_estimate() * trade_contracts
        )

        # Commit the position only after a valid fill (or in dry-run).
        asset.contract_symbol = contract_symbol
        asset.contract_type = contract_type
        asset.contracts_initial = trade_contracts
        asset.contracts_open = trade_contracts
        asset.entry_option_price = est_option_price
        asset.entry_underlying_price = float(fill_price)
        asset.entry_time = bar_time
        asset.t1_hit = False
        asset.banked_trim_pnl = 0.0
        asset.runner_pnl_banked = 0.0
        asset.runner_qty_exited = 0
        asset.stop_price = stop_price
        asset.initial_stop_price = stop_price
        asset.initial_risk_points = round(risk_points, 2)
        asset.hard_stop_price = hard_stop_price
        asset.planned_risk_dollars = round(planned_risk_dollars, 2)
        asset.entry_retest_high = retest_high
        asset.entry_retest_low = retest_low
        asset.mfe_points = 0.0
        asset.mae_points = 0.0
        asset.mfe_option_price = est_option_price
        asset.mae_option_price = est_option_price
        asset.target_hod_lod = round(target_t1, 2)
        asset.target_t2 = round(target_t2, 2)
        asset.retest_level = float(level)
        asset.entry_reason_desc = entry_reason
        asset.state = StrategyState.IN_POSITION
        asset.daily_trade_count += 1
        self.global_trade_count += 1
        asset.traded_levels_today.add(
            ("LONG" if is_long else "SHORT", round(level, 1))
        )

        trade_id = self.trade_logger.start_trade(
            symbol=asset.symbol,
            direction=asset.direction.value,
            contract_symbol=contract_symbol,
            contract_type=contract_type,
            setup_type=retest_label,
            entry_time=bar_time,
            entry_underlying_price=fill_price,
            entry_option_price=est_option_price,
            initial_contracts=trade_contracts,
            entry_reason=entry_reason,
            retest_level=level,
            stop_price=stop_price,
            target_t1=asset.target_hod_lod,
            target_t2=asset.target_t2,
            initial_stop_price=stop_price,
            initial_risk_points=asset.initial_risk_points,
            hard_stop_price=hard_stop_price,
            planned_risk_dollars=asset.planned_risk_dollars,
            retest_low=retest_low,
            retest_high=retest_high,
        )
        asset.trade_id = trade_id

        self.log_callback(
            f"⚡ ENTRY TRIGGERED [{trade_id}]: {asset.symbol} {asset.direction.value} "
            f"({contract_symbol}) @ ${fill_price:.2f} (Opt: ${est_option_price:.2f}) | "
            f"Qty: {trade_contracts} | Stop: ${asset.stop_price:.2f} | "
            f"Hard 1R: ${asset.hard_stop_price:.2f} (R=${asset.initial_risk_points:.2f}, "
            f"risk=${asset.planned_risk_dollars:.0f}) | "
            f"T1: ${asset.target_hod_lod:.2f} | T2: ${asset.target_t2:.2f}"
        )
        return True

    # ─── Position management ───

    def _manage_position(
        self,
        asset: AssetState,
        bar: Dict[str, Any],
        vwap: float,
        ema9: float,
        atr: float,
    ):
        bar = _normalize_bar(bar)
        current_price = bar["close"]
        bar_high = bar["high"]
        bar_low = bar["low"]
        bar_time = bar["timestamp"].to_pydatetime()

        # Track excursions before any exit so the journal records what the
        # trade actually offered. Option values are estimated from the same
        # delta used for sizing; entry/exit fills remain the broker's prices.
        if asset.entry_option_price > 0:
            if asset.mfe_option_price <= 0:
                asset.mfe_option_price = asset.entry_option_price
            if asset.mae_option_price <= 0:
                asset.mae_option_price = asset.entry_option_price
        if asset.direction == TradeDirection.LONG:
            asset.mfe_points = max(
                asset.mfe_points, max(0.0, bar_high - asset.entry_underlying_price)
            )
            asset.mae_points = max(
                asset.mae_points, max(0.0, asset.entry_underlying_price - bar_low)
            )
        else:
            asset.mfe_points = max(
                asset.mfe_points, max(0.0, asset.entry_underlying_price - bar_low)
            )
            asset.mae_points = max(
                asset.mae_points, max(0.0, bar_high - asset.entry_underlying_price)
            )
        delta_est = self._option_delta_estimate()
        asset.mfe_option_price = max(
            asset.mfe_option_price,
            asset.entry_option_price + asset.mfe_points * delta_est,
        )
        asset.mae_option_price = min(
            asset.mae_option_price,
            max(0.01, asset.entry_option_price - asset.mae_points * delta_est),
        )

        # Hard flatten at 15:30 ET. A bar timestamped 15:29 covers the final
        # minute before the flatten time and ends at 15:30.
        bar_end_time = (bar["timestamp"] + pd.Timedelta(minutes=1)).time()
        if bar_end_time >= datetime.time(15, 30):
            self.log_callback(f"[{asset.symbol}] EOD FLATTEN AT 15:30 ET")
            self._exit_trade(asset, current_price, reason="EOD_FLATTEN", bar_time=bar_time)
            return

        # Optional per-symbol dollar loss cap.
        if asset.max_loss_per_trade > 0:
            pts = (
                current_price - asset.entry_underlying_price
                if asset.direction == TradeDirection.LONG
                else asset.entry_underlying_price - current_price
            )
            approx_opt_pnl = pts * 100.0 * delta_est * asset.contracts_open
            if approx_opt_pnl <= -asset.max_loss_per_trade:
                self.log_callback(f"[{asset.symbol}] MAX LOSS CAP HIT (-${asset.max_loss_per_trade:.2f})")
                self._exit_trade(asset, current_price, reason="MAX_LOSS_CAP", bar_time=bar_time)
                return

        # The first eligible 5-minute close is the first one whose bucket
        # started at or after the entry minute. A candle that completed before
        # entry cannot stop the trade out.
        entry_floor = None
        if asset.entry_time is not None:
            entry_floor = pd.Timestamp(asset.entry_time).floor("5min")
        bar5 = self._last_completed_5m(
            asset.symbol, bar["timestamp"], include_bar=bar, min_label=entry_floor
        )
        close5 = bar5["close"] if bar5 is not None else None

        if asset.direction == TradeDirection.LONG:
            # 0. Hard 1R capital-protection stop. It sits beyond the thesis
            # stop, so normal wicks still hold; it only fires on a real
            # overshoot. Disabled once T1 has moved the stop to breakeven.
            if (
                not asset.t1_hit
                and asset.hard_stop_price > 0
                and asset.hard_stop_price < asset.stop_price - 1e-9
                and bar_low <= asset.hard_stop_price
            ):
                self._exit_trade(
                    asset, asset.hard_stop_price, reason="HARD_STOP", bar_time=bar_time
                )
                return

            # 1. Intrabar blow-through backup (caps gap risk). Pre-T1 only:
            # after T1 the runner stop is at/above breakeven and exits on the
            # 1-minute close, so a deep wick there is a profitable trail exit,
            # not a failed setup (it used to trigger the loss lockout).
            if not asset.t1_hit and bar_low <= asset.stop_price - BLOWTHROUGH_ATR * atr:
                self._exit_trade(
                    asset, current_price, reason="BLOWTHROUGH_STOP", bar_time=bar_time
                )
                return

            if self._update_breakeven_lock(asset, bar_time):
                if current_price < asset.stop_price:
                    self._exit_trade(
                        asset, current_price, reason="BREAKEVEN_STOP", bar_time=bar_time
                    )
                    return
            elif not asset.t1_hit:
                # 2. Pre-T1 stop: completed 5-minute close through the stop.
                if close5 is not None and close5 < asset.stop_price:
                    self._exit_trade(
                        asset, current_price, reason="STOP_LOSS", bar_time=bar_time
                    )
                    return
                if (
                    close5 is not None
                    and bar_low <= asset.stop_price
                    and close5 >= asset.stop_price
                ):
                    self._log_stop_held(asset, bar5, bar, close5)

            else:
                # 3. Runner stop uses the 1-minute close for tighter protection.
                if current_price < asset.stop_price:
                    self._exit_trade(
                        asset,
                        current_price,
                        reason=(
                            "T2_TRAIL_STOP"
                            if asset.t2_trail_active
                            else "TRAIL_STOP"
                        ),
                        bar_time=bar_time,
                    )
                    return

            # 4. T1: trim the configured fraction on the first print of HOD/LOD.
            if not asset.t1_hit and bar_high >= asset.target_hod_lod:
                self._trim_t1(
                    asset, bar_time, trigger_price=asset.target_hod_lod
                )
                if asset.state != StrategyState.IN_POSITION:
                    return

            # 5. T2: close the runner on the LOD/HOD extension. When momentum
            # is still with the trade after T2 prints, convert the target into
            # a trailing take-profit instead of exiting into a trend.
            if asset.t1_hit and asset.t2_trail_active:
                self._update_t2_trail(asset, bar, atr, bar_time, is_long=True)
            elif asset.t1_hit and bar_high >= asset.target_t2:
                if self.enable_t2_trail and self._t2_trail_momentum(asset, bar, atr):
                    self._activate_t2_trail(asset, bar, atr, bar_time, is_long=True)
                else:
                    self._exit_trade(
                        asset, asset.target_t2, reason="T2_TARGET_HIT", bar_time=bar_time
                    )
                return

            # 6. Trail the runner under the prior completed 5-minute low. The
            # T2 ATR trail replaces this once the trailing take-profit is live.
            if asset.t1_hit and not asset.t2_trail_active:
                self._update_trail(asset, bar5, ema9, bar_time, is_long=True)

        elif asset.direction == TradeDirection.SHORT:
            # 0. Hard 1R capital-protection stop (see the long side).
            if (
                not asset.t1_hit
                and asset.hard_stop_price > 0
                and asset.hard_stop_price > asset.stop_price + 1e-9
                and bar_high >= asset.hard_stop_price
            ):
                self._exit_trade(
                    asset, asset.hard_stop_price, reason="HARD_STOP", bar_time=bar_time
                )
                return

            if not asset.t1_hit and bar_high >= asset.stop_price + BLOWTHROUGH_ATR * atr:
                self._exit_trade(
                    asset, current_price, reason="BLOWTHROUGH_STOP", bar_time=bar_time
                )
                return

            if self._update_breakeven_lock(asset, bar_time):
                if current_price > asset.stop_price:
                    self._exit_trade(
                        asset, current_price, reason="BREAKEVEN_STOP", bar_time=bar_time
                    )
                    return
            elif not asset.t1_hit:
                if close5 is not None and close5 > asset.stop_price:
                    self._exit_trade(
                        asset, current_price, reason="STOP_LOSS", bar_time=bar_time
                    )
                    return
                if (
                    close5 is not None
                    and bar_high >= asset.stop_price
                    and close5 <= asset.stop_price
                ):
                    self._log_stop_held(asset, bar5, bar, close5)
            else:
                if current_price > asset.stop_price:
                    self._exit_trade(
                        asset,
                        current_price,
                        reason=(
                            "T2_TRAIL_STOP"
                            if asset.t2_trail_active
                            else "TRAIL_STOP"
                        ),
                        bar_time=bar_time,
                    )
                    return

            if not asset.t1_hit and bar_low <= asset.target_hod_lod:
                self._trim_t1(
                    asset, bar_time, trigger_price=asset.target_hod_lod
                )
                if asset.state != StrategyState.IN_POSITION:
                    return

            if asset.t1_hit and asset.t2_trail_active:
                self._update_t2_trail(asset, bar, atr, bar_time, is_long=False)
            elif asset.t1_hit and bar_low <= asset.target_t2:
                if self.enable_t2_trail and self._t2_trail_momentum(asset, bar, atr):
                    self._activate_t2_trail(asset, bar, atr, bar_time, is_long=False)
                else:
                    self._exit_trade(
                        asset, asset.target_t2, reason="T2_TARGET_HIT", bar_time=bar_time
                    )
                return

            if asset.t1_hit and not asset.t2_trail_active:
                self._update_trail(asset, bar5, ema9, bar_time, is_long=False)

    def _update_breakeven_lock(
        self, asset: AssetState, bar_time: datetime.datetime
    ) -> bool:
        """Return True while the pre-T1 breakeven lock governs the stop.

        Activates once MFE reaches ``breakeven_at_r`` x the initial risk unit:
        the stop moves to the entry price and is checked on 1-minute closes.
        After T1 the normal runner trail takes over (it is never below
        breakeven either).
        """
        if self.breakeven_at_r <= 0 or asset.t1_hit:
            return False
        if not asset.be_locked:
            risk = asset.initial_risk_points
            if risk <= 0 or asset.mfe_points < self.breakeven_at_r * risk:
                return False
            asset.be_locked = True
            old_stop = asset.stop_price
            asset.stop_price = asset.entry_underlying_price
            msg = (
                f"[{asset.symbol}] +{self.breakeven_at_r:.2f}R reached before T1; "
                f"stop {old_stop:.2f} -> breakeven {asset.stop_price:.2f}"
            )
            self.log_callback(msg)
            if asset.trade_id:
                self.trade_logger.record_event(
                    trade_id=asset.trade_id,
                    timestamp=bar_time,
                    event_type="BREAKEVEN_LOCK",
                    description=msg,
                    underlying_price=asset.stop_price,
                    details={"old_stop": old_stop, "new_stop": asset.stop_price},
                )
        return True

    def _log_stop_held(
        self,
        asset: AssetState,
        bar5: Optional[Dict[str, Any]],
        bar: Dict[str, Any],
        close5: float,
    ):
        """Log a wick through the stop that did not close through it.

        This is the audit trail for the "wicks don't stop you out" rule.
        """
        if bar5 is None:
            return
        label = bar5["timestamp"]
        if asset.last_stop_hold_ts is not None and asset.last_stop_hold_ts == label:
            return
        asset.last_stop_hold_ts = label

        side = "low" if asset.direction == TradeDirection.LONG else "high"
        wick = bar["low"] if asset.direction == TradeDirection.LONG else bar["high"]
        msg = (
            f"[{asset.symbol}] STOP HELD: wick {side} ${wick:.2f} breached "
            f"stop ${asset.stop_price:.2f}, but 5m close ${close5:.2f} held"
        )
        self.log_callback(msg)
        if asset.trade_id:
            self.trade_logger.record_event(
                trade_id=asset.trade_id,
                timestamp=bar["timestamp"].to_pydatetime(),
                event_type="STOP_HELD",
                description=msg,
                underlying_price=bar["close"],
                details={
                    "wick": wick,
                    "stop_price": asset.stop_price,
                    "five_min_close": close5,
                },
            )

    def _trim_t1(
        self,
        asset: AssetState,
        bar_time: datetime.datetime,
        trigger_price: float,
    ):
        if asset.contracts_open < 2:
            # Cannot split a single contract; protect the position instead.
            asset.t1_hit = True
            asset.stop_price = asset.entry_underlying_price
            self.log_callback(
                f"[{asset.symbol}] T1 HIT but only 1 contract open; no trim possible. "
                f"Stop -> Breakeven ${asset.stop_price:.2f}"
            )
            return

        contracts_before = asset.contracts_open
        trim_qty = max(1, int(round(contracts_before * self.t1_trim_fraction)))
        trim_qty = min(trim_qty, max(0, contracts_before - 1))
        if trim_qty <= 0:
            asset.t1_hit = True
            asset.stop_price = asset.entry_underlying_price
            return
        trim_option_price = None

        if not self.dry_run and self.executor and asset.contract_symbol:
            res = self.executor.sell_to_close(
                contract_symbol=asset.contract_symbol, qty=trim_qty, reason="T1_TRIM"
            )
            filled = int(res.get("filled_qty") or 0)
            if not res.get("success", False) or filled <= 0:
                self.log_callback(
                    f"[!] T1 trim not filled for {asset.symbol}: "
                    f"{res.get('error') or res.get('status')}. Will retry."
                )
                return
            trim_qty = min(trim_qty, filled)
            if res.get("filled_avg_price"):
                trim_option_price = float(res["filled_avg_price"])

        if trim_option_price is None:
            if asset.direction == TradeDirection.LONG:
                pts = trigger_price - asset.entry_underlying_price
            else:
                pts = asset.entry_underlying_price - trigger_price
            trim_option_price = max(
                0.05,
                round(
                    asset.entry_option_price + pts * self._option_delta_estimate(), 2
                ),
            )

        asset.contracts_open -= trim_qty
        asset.t1_hit = True
        asset.stop_price = asset.entry_underlying_price

        trim_pnl = (trim_option_price - asset.entry_option_price) * 100.0 * trim_qty
        asset.banked_trim_pnl += trim_pnl

        trim_reason = (
            f"T1 target reached at session "
            f"{'HOD' if asset.direction == TradeDirection.LONG else 'LOD'} "
            f"(${asset.target_hod_lod:.2f})"
        )
        if asset.trade_id:
            self.trade_logger.record_trim(
                trade_id=asset.trade_id,
                trim_time=bar_time,
                trim_underlying_price=trigger_price,
                trim_option_price=trim_option_price,
                trim_qty=trim_qty,
                trim_reason=trim_reason,
                banked_trim_pnl=trim_pnl,
            )

        self.log_callback(
            f"[{asset.symbol}] T1 HIT! Banked {trim_qty}/{contracts_before} trim "
            f"({trim_qty}x) @ ${trigger_price:.2f} "
            f"(PnL: ${trim_pnl:+,.2f}). Stop -> Breakeven ${asset.entry_underlying_price:.2f}"
        )

    def _t2_trail_momentum(
        self, asset: AssetState, bar: Dict[str, Any], atr: float
    ) -> bool:
        """True when the T2 print is a continuation, not just a wick.

        The target only becomes a trailing take-profit when the same 1-minute
        bar closes at or beyond T2. A bar that merely pokes through T2 and
        closes back inside still exits at the original target.
        """
        buffer = self.t2_trail_momentum_atr * atr
        if asset.direction == TradeDirection.LONG:
            return bar["close"] >= asset.target_t2 + buffer - 1e-9
        return bar["close"] <= asset.target_t2 - buffer + 1e-9

    def _activate_t2_trail(
        self,
        asset: AssetState,
        bar: Dict[str, Any],
        atr: float,
        bar_time: datetime.datetime,
        is_long: bool,
    ):
        """Convert a hit T2 into a trailing take-profit.

        The stop is never worse than T2, so the trade cannot give back the
        target profit it already earned. From there it trails the best print
        since T2 by ``t2_trail_atr`` ATR and exits on the first 1-minute close
        back through that trail.
        """
        asset.t2_trail_active = True
        old_stop = asset.stop_price
        if is_long:
            asset.t2_trail_best = max(bar["high"], asset.target_t2)
            trail = max(
                asset.target_t2,
                asset.t2_trail_best - self.t2_trail_atr * atr,
            )
            asset.stop_price = round(max(asset.stop_price, trail), 2)
            best = asset.t2_trail_best
        else:
            asset.t2_trail_best = min(bar["low"], asset.target_t2)
            trail = min(
                asset.target_t2,
                asset.t2_trail_best + self.t2_trail_atr * atr,
            )
            asset.stop_price = round(min(asset.stop_price, trail), 2)
            best = asset.t2_trail_best

        msg = (
            f"[{asset.symbol}] T2 HIT at ${asset.target_t2:.2f} with momentum "
            f"still with the trade; trailing take-profit ON "
            f"(best ${best:.2f}, stop ${asset.stop_price:.2f}, "
            f"trail {self.t2_trail_atr:.2f} ATR)"
        )
        self.log_callback(msg)
        if asset.trade_id:
            self.trade_logger.record_event(
                trade_id=asset.trade_id,
                timestamp=bar_time,
                event_type="T2_TRAIL_STOP",
                description=msg,
                underlying_price=asset.stop_price,
                details={
                    "old_stop": old_stop,
                    "new_stop": asset.stop_price,
                    "t2_target": asset.target_t2,
                    "best_price": best,
                    "trail_atr": self.t2_trail_atr,
                },
            )

    def _update_t2_trail(
        self,
        asset: AssetState,
        bar: Dict[str, Any],
        atr: float,
        bar_time: datetime.datetime,
        is_long: bool,
    ):
        old_stop = asset.stop_price
        if is_long:
            asset.t2_trail_best = max(asset.t2_trail_best, bar["high"])
            trail = max(
                asset.target_t2,
                asset.t2_trail_best - self.t2_trail_atr * atr,
            )
            if trail <= asset.stop_price + 1e-9:
                return
            asset.stop_price = round(trail, 2)
            detail = f"best high ${asset.t2_trail_best:.2f}"
        else:
            asset.t2_trail_best = min(asset.t2_trail_best, bar["low"])
            trail = min(
                asset.target_t2,
                asset.t2_trail_best + self.t2_trail_atr * atr,
            )
            if trail >= asset.stop_price - 1e-9:
                return
            asset.stop_price = round(trail, 2)
            detail = f"best low ${asset.t2_trail_best:.2f}"

        if asset.trade_id:
            self.trade_logger.record_event(
                trade_id=asset.trade_id,
                timestamp=bar_time,
                event_type="T2_TRAIL_STOP",
                description=(
                    f"T2 trailing take-profit moved from ${old_stop:.2f} to "
                    f"${asset.stop_price:.2f} ({detail})"
                ),
                underlying_price=asset.stop_price,
                details={"old_stop": old_stop, "new_stop": asset.stop_price},
            )

    def _update_trail(
        self,
        asset: AssetState,
        bar5: Optional[Dict[str, Any]],
        ema9: float,
        bar_time: datetime.datetime,
        is_long: bool,
    ):
        if bar5 is None:
            return

        if is_long:
            # Primary trail: prior completed 5-minute low, never below
            # breakeven. The 9 EMA is no longer mixed into the stop because it
            # tightened runners too early on the losing trades.
            trail = max(
                bar5["low"] - TRAIL_BUFFER,
                asset.entry_underlying_price,
            )
            if trail > asset.stop_price + 1e-9:
                old_stop = asset.stop_price
                asset.stop_price = round(trail, 2)
                if asset.trade_id:
                    self.trade_logger.record_event(
                        trade_id=asset.trade_id,
                        timestamp=bar_time,
                        event_type="TRAIL_STOP",
                        description=(
                            f"Trailing stop adjusted from ${old_stop:.2f} to "
                            f"${asset.stop_price:.2f} (prior 5m low ${bar5['low']:.2f})"
                        ),
                        underlying_price=asset.stop_price,
                        details={"old_stop": old_stop, "new_stop": asset.stop_price},
                    )
        else:
            trail = min(
                bar5["high"] + TRAIL_BUFFER,
                asset.entry_underlying_price,
            )
            if trail < asset.stop_price - 1e-9:
                old_stop = asset.stop_price
                asset.stop_price = round(trail, 2)
                if asset.trade_id:
                    self.trade_logger.record_event(
                        trade_id=asset.trade_id,
                        timestamp=bar_time,
                        event_type="TRAIL_STOP",
                        description=(
                            f"Trailing stop adjusted from ${old_stop:.2f} to "
                            f"${asset.stop_price:.2f} (prior 5m high ${bar5['high']:.2f})"
                        ),
                        underlying_price=asset.stop_price,
                        details={"old_stop": old_stop, "new_stop": asset.stop_price},
                    )

    # ─── Exit execution ───

    def _exit_trade(
        self,
        asset: AssetState,
        exit_price: float,
        reason: str,
        bar_time: Optional[datetime.datetime] = None,
    ) -> bool:
        exit_dt = bar_time or datetime.datetime.now()
        remaining_qty = asset.contracts_open
        if remaining_qty <= 0:
            asset.state = StrategyState.IDLE
            return True

        exit_option_price: Optional[float] = None
        filled_qty = remaining_qty

        if not self.dry_run and self.executor and asset.contract_symbol:
            try:
                res = self.executor.sell_to_close(
                    contract_symbol=asset.contract_symbol,
                    qty=remaining_qty,
                    reason=reason,
                )
                filled_qty = int(res.get("filled_qty") or 0)
                if not res.get("success", False) or filled_qty <= 0:
                    self.log_callback(
                        f"[!] EXIT NOT FILLED for {asset.symbol} ({reason}): "
                        f"{res.get('error') or res.get('status')}. Position remains open; will retry."
                    )
                    return False
                if res.get("filled_avg_price"):
                    exit_option_price = float(res["filled_avg_price"])
            except Exception as e:
                self.log_callback(
                    f"[!] Broker sell failed for {asset.symbol} ({reason}): {e}. "
                    f"Position remains open; will retry."
                )
                return False

        # Underlying points for the portion actually exited.
        if asset.direction == TradeDirection.LONG:
            pts = exit_price - asset.entry_underlying_price
        else:
            pts = asset.entry_underlying_price - exit_price

        if exit_option_price is None:
            exit_option_price = max(
                0.01,
                round(
                    asset.entry_option_price
                    + pts * self._option_delta_estimate(),
                    2,
                ),
            )

        realized_runner_pnl = (
            (exit_option_price - asset.entry_option_price) * 100.0 * filled_qty
        )
        asset.runner_pnl_banked += realized_runner_pnl
        asset.runner_qty_exited += filled_qty

        # A partial fill must not close the trade record while the broker still
        # holds contracts. Keep managing and retry the remainder.
        if filled_qty < remaining_qty:
            asset.contracts_open -= filled_qty
            self.log_callback(
                f"[!] Partial exit for {asset.symbol} ({reason}): {filled_qty}/{remaining_qty} "
                f"filled. {asset.contracts_open} contract(s) remain open."
            )
            if asset.trade_id:
                self.trade_logger.record_event(
                    trade_id=asset.trade_id,
                    timestamp=exit_dt,
                    event_type="PARTIAL_EXIT",
                    description=(
                        f"Partial exit {filled_qty}/{remaining_qty} at ${exit_option_price:.2f}; "
                        f"{asset.contracts_open} remain open"
                    ),
                    underlying_price=exit_price,
                    option_price=exit_option_price,
                    qty=filled_qty,
                    details={"reason": reason},
                )
            return False

        runner_pnl = asset.runner_pnl_banked
        total_net_pnl = asset.banked_trim_pnl + runner_pnl

        detailed_reason = self._detailed_exit_reason(asset, reason)

        if asset.trade_id:
            self.trade_logger.close_trade(
                trade_id=asset.trade_id,
                exit_time=exit_dt,
                exit_underlying_price=exit_price,
                exit_option_price=exit_option_price,
                exit_reason=reason,
                detailed_exit_reason=detailed_reason,
                runner_pnl=runner_pnl,
                remaining_qty=asset.runner_qty_exited,
                final_exit_qty=filled_qty,
                mfe_points=asset.mfe_points,
                mae_points=asset.mae_points,
                mfe_option_price=asset.mfe_option_price,
                mae_option_price=asset.mae_option_price,
            )

        self.log_callback(
            f"[{asset.symbol}] TRADE CLOSED ({reason}) @ ${exit_price:.2f} "
            f"(Opt: ${exit_option_price:.2f}) | Underlying: {pts:+.2f} pts | "
            f"Runner PnL: ${runner_pnl:+,.2f} | Total Net PnL: ${total_net_pnl:+,.2f} | "
            f"Reason: {detailed_reason}"
        )

        self.trade_log.append(
            {
                "timestamp": exit_dt,
                "symbol": asset.symbol,
                "direction": asset.direction.value if asset.direction else "",
                "setup_type": asset.setup_type.value if asset.setup_type else "TYPE_A",
                "entry_price": asset.entry_underlying_price,
                "exit_price": exit_price,
                "points": round(pts, 2),
                "reason": reason,
                "contract": asset.contract_symbol or "SIM",
            }
        )

        # Loss/capital-protection lockout: a negative total OR a failed setup
        # (stopped out) ends the day, even if a trim happened to leave the
        # trade net positive.
        setup_failed = reason in (
            "STOP_LOSS",
            "BLOWTHROUGH_STOP",
            "HARD_STOP",
            "MAX_LOSS_CAP",
            "5M_CLOSE_STOP",
        )
        if total_net_pnl < 0 or setup_failed:
            self.had_loss_today = True
            if setup_failed:
                self.log_callback(
                    f"[{asset.symbol}] ⚠️ SETUP FAILED — loss lockout active, no more trades today"
                )
            else:
                self.log_callback(
                    f"[{asset.symbol}] ⚠️ LOSS LOCKOUT ACTIVATED — no more trades today"
                )

        self._reset_position_state(asset)
        return True

    def _detailed_exit_reason(self, asset: AssetState, reason: str) -> str:
        if reason == "T2_TARGET_HIT":
            return (
                f"Runner target reached at ${asset.target_t2:.2f} "
                f"(2-3R clamp of the 0.5x premarket-range extension)"
            )
        if reason == "T2_TRAIL_STOP":
            return (
                f"Trailing take-profit after T2 (${asset.target_t2:.2f}) "
                f"exited at the trailing stop ${asset.stop_price:.2f}"
            )
        if reason == "STOP_LOSS":
            return (
                f"First completed 5-minute close through the initial stop "
                f"(${asset.stop_price:.2f}); wicks alone do not exit"
            )
        if reason == "BLOWTHROUGH_STOP":
            return (
                f"Intrabar blow-through beyond the stop (${asset.stop_price:.2f}) "
                f"by more than 0.5 x ATR"
            )
        if reason == "HARD_STOP":
            return (
                f"Hard 1R capital-protection stop at ${asset.hard_stop_price:.2f} "
                f"(planned risk ${asset.planned_risk_dollars:.2f})"
            )
        if reason == "BREAKEVEN_STOP":
            return (
                f"Closed back through entry after reaching "
                f"+{self.breakeven_at_r:.2f}R before T1"
            )
        if reason == "TRAIL_STOP":
            return f"Runner retraced through the trailing stop at ${asset.stop_price:.2f}"
        if reason == "MAX_LOSS_CAP":
            return f"Exceeded risk parameter: max loss cap of ${asset.max_loss_per_trade:.2f} reached"
        if reason == "EOD_FLATTEN":
            return "15:30 ET session-close safety flatten"
        if reason == "MAX_HOLD_TIME":
            return "Maximum trade holding window elapsed"
        return f"Trade exited on condition: {reason}"

    def _reset_position_state(self, asset: AssetState):
        asset.state = StrategyState.IDLE
        asset.contracts_open = 0
        asset.contracts_initial = 0
        asset.contract_symbol = None
        asset.trade_id = None
        asset.t1_hit = False
        asset.entry_time = None
        asset.entry_underlying_price = 0.0
        asset.entry_option_price = 0.0
        asset.stop_price = 0.0
        asset.initial_stop_price = 0.0
        asset.initial_risk_points = 0.0
        asset.hard_stop_price = 0.0
        asset.planned_risk_dollars = 0.0
        asset.entry_retest_high = 0.0
        asset.entry_retest_low = 0.0
        asset.mfe_points = 0.0
        asset.mae_points = 0.0
        asset.mfe_option_price = 0.0
        asset.mae_option_price = 0.0
        asset.target_hod_lod = 0.0
        asset.target_t2 = 0.0
        asset.t2_trail_active = False
        asset.t2_trail_best = 0.0
        asset.be_locked = False
        asset.banked_trim_pnl = 0.0
        asset.runner_pnl_banked = 0.0
        asset.runner_qty_exited = 0
        asset.setup_type = None
        asset.direction = None
        asset.armed_time = None
        asset.room_gate_warned = False
        asset.weak_retest_warned = False
        asset.chase_warned = False
        asset.index_trend_warned = False

    # ─── Restart reconciliation ───

    def reconcile_open_positions(self):
        """Rebuild in-memory state for positions opened before a restart.

        Without this a restarted daemon would believe it is flat and could open
        a second position while the broker is still holding the first.
        """
        if self.dry_run or self.executor is None:
            return

        try:
            broker_positions = self.executor.get_open_positions()
        except Exception as e:
            self.log_callback(f"[!] Could not read broker positions for reconciliation: {e}")
            return

        open_trades = [
            t for t in self.trade_logger.trades.values() if t.status == "OPEN"
        ]
        today = datetime.datetime.now(ZoneInfo(ET_TZ)).date()
        today_str = today.isoformat()

        for pos in broker_positions:
            contract = pos.get("symbol", "")
            qty = int(pos.get("qty") or 0)
            if qty <= 0:
                continue

            trade = next((t for t in open_trades if t.contract_symbol == contract), None)
            if trade is None:
                self.log_callback(
                    f"[!] UNMANAGED BROKER POSITION: {contract} x{qty} has no open trade record. "
                    f"Manual review required."
                )
                continue

            asset = self.assets.get(trade.symbol)
            if asset is None:
                continue

            try:
                entry_dt = datetime.datetime.strptime(trade.entry_time, "%Y-%m-%d %H:%M:%S")
            except Exception:
                entry_dt = datetime.datetime.now()

            asset.current_date = today
            asset.state = StrategyState.IN_POSITION
            asset.direction = (
                TradeDirection.LONG if trade.direction == "LONG" else TradeDirection.SHORT
            )
            asset.setup_type = (
                SetupType.TYPE_B if trade.setup_type == "TYPE_B" else SetupType.TYPE_A
            )
            asset.contract_symbol = trade.contract_symbol
            asset.contract_type = trade.contract_type
            asset.entry_time = entry_dt
            asset.entry_underlying_price = trade.entry_underlying_price
            asset.entry_option_price = trade.entry_option_price
            asset.contracts_initial = trade.initial_contracts
            asset.contracts_open = qty
            asset.t1_hit = trade.trimmed
            asset.target_hod_lod = trade.target_t1
            asset.target_t2 = trade.target_t2
            asset.stop_price = trade.stop_price
            asset.initial_stop_price = trade.initial_stop_price or trade.stop_price
            asset.initial_risk_points = trade.initial_risk_points
            asset.hard_stop_price = trade.hard_stop_price
            asset.planned_risk_dollars = trade.planned_risk_dollars
            asset.entry_retest_high = trade.retest_high
            asset.entry_retest_low = trade.retest_low
            asset.mfe_points = trade.mfe_points
            asset.mae_points = trade.mae_points
            asset.mfe_option_price = trade.mfe_option_price
            asset.mae_option_price = trade.mae_option_price
            asset.trade_id = trade.trade_id
            asset.retest_level = trade.retest_level
            asset.banked_trim_pnl = trade.banked_trim_pnl
            asset.runner_pnl_banked = 0.0
            asset.runner_qty_exited = 0

            self.log_callback(
                f"[{asset.symbol}] ♻️ RECONCILED OPEN POSITION: {contract} x{qty} "
                f"{asset.direction.value} | Stop ${asset.stop_price:.2f} | "
                f"T1 ${asset.target_hod_lod:.2f} | T2 ${asset.target_t2:.2f}"
            )

        # Rehydrate the day's discipline counters from the trade journal.
        today_trades = [t for t in self.trade_logger.trades.values() if t.date == today_str]
        self.global_trade_date = today
        self.global_trade_count = len(today_trades)
        self.had_loss_today = any(
            t.status == "CLOSED"
            and (t.setup_failed or t.total_net_pnl < 0)
            for t in today_trades
        )
        for asset in self.assets.values():
            asset.daily_trade_count = sum(1 for t in today_trades if t.symbol == asset.symbol)
