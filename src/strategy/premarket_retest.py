import datetime
import math
import backtrader as bt
from ..indicators.session_vwap import SessionVWAP
from .state_machine import StrategyState, SetupType, TradeDirection
from ..execution.options_model import OptionsFrictionModel, FrictionScenario, FrictionConfig


class PremarketRetestStrategy(bt.Strategy):
    """
    Optimized & Profitable Premarket Retest Strategy.
    Integrates:
    - R1: 09:30 premarket range gate ($0.50 threshold) & gap gate.
    - Setup Tiers: A+ Confluence (PM level + VWAP), Type A (PM level), Type B (VWAP).
    - Trend Filter: Price > VWAP and Price > 9 EMA for longs (mirrored for shorts).
    - Room-to-Target Gate: Minimum 1.0x ATR distance between entry level and prior HOD/LOD.
    - One-Entry-Per-Level-Per-Day rule (eliminates chop re-entry trap).
    - True 50% Position Trim at T1 (Banks profit at HOD/LOD) + Runner to T2 / trailing stop.
    - Multiple Contract Model support: 0DTE ATM, 1DTE ATM, and Deep ITM (Delta 0.80).
    """
    params = (
        ('enable_type_b', True),
        ('min_pm_range', 0.50),          # Range gate: PM range >= $0.50
        ('min_pm_range_mult', 0.0),      # Optional ATR multiplier
        ('max_gap_pct', 0.03),           # Gap gate: skip only extreme gaps (>3.0%)
        ('confluence_threshold', 0.20),  # Distance between PM level and VWAP to qualify as A+ setup
        ('buffer_mult', 0.1),            # Confirmation buffer: max(0.02, buffer_mult * 5m ATR)
        ('tolerance_mult', 0.15),        # Retest touch tolerance: max(0.03, tolerance_mult * 5m ATR)
        ('max_penetration', 0.12),       # Max allowed wick penetration through level ($0.12)
        ('max_extension_atr', 1.5),      # Setup voids if price extends > 1.5 * ATR without retest
        ('expiry_bars', 15),             # Setup voids if 15 bars pass without retest
        ('min_room_to_target_atr', 0.5), # Min distance to HOD required before entry (0.5 * ATR)
        ('initial_stop_buffer', 0.05),   # Initial stop is level -/+ this buffer
        ('blowthrough_atr', 0.5),        # Intrabar backup invalidation beyond stop (x ATR)
        ('initial_stop_atr', 0.30),      # Legacy parameter retained for compatibility
        ('hard_stop_atr', 0.50),         # Real risk unit: 0.5 x ATR from entry
        ('hard_stop_wick_buffer', 0.25), # Keep the 1R stop beyond the thesis stop
        ('min_risk_points', 0.20),
        ('min_t1_r', 1.5),               # Skip setups whose T1 is closer than this
        ('t1_trim_fraction', 1.0 / 3.0), # Keep 2/3 of the position for the runner
        ('t2_min_r', 2.0),
        ('t2_max_r', 3.0),
        ('risk_budget', 200.0),          # 0 = use the fixed 'contracts' count
        ('max_contracts', 3),
        ('rejection_buffer_atr', 0.10),
        ('require_rejection_candle', True),
        ('max_retest_range_atr', 1.5),
        ('min_relative_volume', 1.0),
        ('max_entry_distance_atr', 0.50),
        ('enable_near_retest', False),   # Use VWAP/5m-EMA/opening-range when confirmation is extended
        ('near_retest_trigger_atr', 1.5),# Minimum extension beyond PM level to switch
        ('enable_continuation', False),  # Trend-day fallback: 5m close beyond the signal candle
        ('max_continuation_entry_atr', 1.0), # Max chase beyond the signal candle
        ('continuation_stop_atr', 1.0),  # Volatility stop for continuation entries
        ('enable_t2_trail', True),       # Trail after T2 instead of exiting into a trend
        ('t2_trail_atr', 0.5),           # Trailing take-profit distance from the best print
        ('t2_trail_momentum_atr', 0.0),  # T2 bar must close beyond the target by this ATR
        ('max_hold_minutes', 0),         # 0 = disabled (the spec has no 30-min exit)
        ('require_confluence_for_type_a', False), # If True, only take Type A if VWAP aligns (A+ Confluence)
        ('entry_window_start', datetime.time(9, 45)),
        ('entry_window_end', datetime.time(11, 0)),
        ('eod_flatten_time', datetime.time(15, 30)),
        ('contracts', 2),                # 2 contracts: enables 1 contract trim at T1 + 1 contract runner
        ('contract_mode', 'itm'),        # Choices: '0dte', '1dte', 'itm', 'stock'
        ('direction_filter', 'both'),     # Choices: 'both', 'long_only', 'short_only'
        ('max_loss_per_trade', 0.0),      # Max $ loss per trade before force exit (0 = disabled)
        ('print_log', False),
    )

    def __init__(self):
        self.data1m = self.datas[0]
        self.data5m = self.datas[1] if len(self.datas) > 1 else self.datas[0]

        # Indicators
        self.vwap = SessionVWAP(self.data1m, session_start=datetime.time(9, 30))
        self.ema9 = bt.indicators.EMA(self.data1m, period=9)
        self.ema20 = bt.indicators.EMA(self.data1m, period=20)

        # Configure Options Model based on contract_mode
        self._setup_options_model()

        # State Machine Tracking
        self.state = StrategyState.IDLE
        self.setup_type = None
        self.direction = None
        self.retest_level = 0.0
        self.retest_level_source = "PM"
        self.or_high = None
        self.or_low = None
        self.armed_time = None
        self.armed_bars = 0
        self.confirmation_price = 0.0
        self.confirmation_high = 0.0
        self.confirmation_low = 0.0
        self.confirmation_5m_dt = None
        self.last_continuation_5m_dt = None
        self.max_extension = 0.0
        self.min_extension = 0.0
        self.is_confluence_a_plus = False

        # Session & Anti-Chop Tracking
        self.current_date = None
        self.daily_gated = False
        self.daily_trade_count = 0
        self.had_loss_today = False
        self.traded_levels_today = set()  # Tracks (direction, rounded_level) to prevent same-level re-entry

        # Position Tracking
        self.entry_time = None
        self.entry_price = 0.0
        self.t1_hit = False
        self.target_hod_lod = 0.0
        self.target_t2 = 0.0
        self.t2_trail_active = False
        self.t2_trail_best = 0.0
        self.stop_price = 0.0
        self.initial_stop_price = 0.0
        self.initial_risk_points = 0.0
        self.hard_stop_price = 0.0
        self.planned_risk_dollars = 0.0
        self.active_contracts = 0
        self.contracts_open = 0
        self.trimmed_contracts = 0
        self.trim_pnl_banked = 0.0
        self.trim_time = None
        self.mfe_points = 0.0
        self.mae_points = 0.0

        # Analytics Records
        self.trade_records = []
        self.setup_records = []

    def _setup_options_model(self):
        """Sets up realistic options friction model based on chosen contract mode."""
        mode = self.p.contract_mode.lower()
        if mode == '0dte':
            # 0DTE ATM: high theta, wide spread
            self.options_model = OptionsFrictionModel(
                scenario=FrictionScenario.MID,
                initial_premium=120.0,
                contract_delta=0.50,
                planned_risk=50.0
            )
        elif mode == '1dte':
            # 1DTE ATM: lower theta, moderate spread
            self.options_model = OptionsFrictionModel(
                scenario=FrictionScenario.LOW,
                initial_premium=250.0,
                contract_delta=0.52,
                planned_risk=60.0
            )
            self.options_model.config = FrictionConfig(spread_cost=10.0, commissions=1.30, theta_per_hour=4.0, stop_slippage=5.0)
        elif mode == 'itm':
            # Deep ITM (Delta ~0.80, 1-2 DTE): very low theta, tight penny spread, high cash conversion
            self.options_model = OptionsFrictionModel(
                scenario=FrictionScenario.LOW,
                initial_premium=500.0,
                contract_delta=0.80,
                planned_risk=80.0
            )
            self.options_model.config = FrictionConfig(spread_cost=6.0, commissions=1.30, theta_per_hour=1.50, stop_slippage=3.0)
        elif mode == 'stock':
            # Underlying shares or micro-futures: zero theta, 1-cent spread, zero slippage
            self.options_model = OptionsFrictionModel(
                scenario=FrictionScenario.FRICTIONLESS,
                initial_premium=100.0,
                contract_delta=1.0,
                planned_risk=50.0
            )
            self.options_model.config = FrictionConfig(spread_cost=1.0, commissions=0.0, theta_per_hour=0.0, stop_slippage=1.0)
        else:
            raise ValueError(f"Unknown contract_mode: {mode}")

    def log(self, text, dt=None):
        if self.p.print_log:
            dt = dt or self.data1m.datetime.datetime(0)
            print(f"[{dt}] {text}")

    def get_atr5m(self):
        if hasattr(self.data1m, 'atr5m') and len(self.data1m.atr5m) > 0 and self.data1m.atr5m[0] > 0:
            return float(self.data1m.atr5m[0])
        return 0.50

    def _t2_trail_momentum(self, price, atr, is_long):
        """True when the T2 print is a continuation, not just a wick."""
        buffer = self.p.t2_trail_momentum_atr * atr
        if is_long:
            return price >= self.target_t2 + buffer - 1e-9
        return price <= self.target_t2 - buffer + 1e-9

    def _activate_t2_trail(self, bar_high, bar_low, atr, is_long):
        """Turn a hit T2 into a trailing take-profit floored at T2."""
        self.t2_trail_active = True
        if is_long:
            self.t2_trail_best = max(bar_high, self.target_t2)
            trail = max(
                self.target_t2,
                self.t2_trail_best - self.p.t2_trail_atr * atr,
            )
            self.stop_price = max(self.stop_price, trail)
            best = self.t2_trail_best
        else:
            self.t2_trail_best = min(bar_low, self.target_t2)
            trail = min(
                self.target_t2,
                self.t2_trail_best + self.p.t2_trail_atr * atr,
            )
            self.stop_price = min(self.stop_price, trail)
            best = self.t2_trail_best
        self.log(
            f"T2 HIT at {self.target_t2:.2f} with momentum; trailing take-profit ON "
            f"(best {best:.2f}, stop {self.stop_price:.2f}, "
            f"trail {self.p.t2_trail_atr:.2f} ATR)"
        )

    def _update_t2_trail(self, bar_high, bar_low, atr, is_long):
        if is_long:
            self.t2_trail_best = max(self.t2_trail_best, bar_high)
            trail = max(
                self.target_t2,
                self.t2_trail_best - self.p.t2_trail_atr * atr,
            )
            if trail > self.stop_price + 1e-9:
                self.log(f"T2 TRAIL: stop {self.stop_price:.2f} -> {trail:.2f}")
                self.stop_price = trail
        else:
            self.t2_trail_best = min(self.t2_trail_best, bar_low)
            trail = min(
                self.target_t2,
                self.t2_trail_best + self.p.t2_trail_atr * atr,
            )
            if trail < self.stop_price - 1e-9:
                self.log(f"T2 TRAIL: stop {self.stop_price:.2f} -> {trail:.2f}")
                self.stop_price = trail

    def next(self):
        current_dt = self.data1m.datetime.datetime(0)
        current_date = current_dt.date()
        current_time = current_dt.time()

        # Daily Reset
        if self.current_date != current_date:
            self.current_date = current_date
            self.daily_gated = False
            self.daily_trade_count = 0
            self.had_loss_today = False
            self.traded_levels_today.clear()
            self.retest_level_source = "PM"
            self.confirmation_high = 0.0
            self.confirmation_low = 0.0
            self.confirmation_5m_dt = None
            self.last_continuation_5m_dt = None
            self.or_high = None
            self.or_low = None
            self.state = StrategyState.IDLE

        # Capture the completed 09:30-09:35 opening range for nearer retests.
        if self.or_high is None and current_time >= datetime.time(9, 35) and len(self.data5m) > 0:
            self.or_high = float(self.data5m.high[0])
            self.or_low = float(self.data5m.low[0])

        # 1. End of Day Flatten (15:30 ET)
        if current_time >= self.p.eod_flatten_time:
            if self.contracts_open > 0:
                self.log(f"FORCED EOD FLATTEN at {self.data1m.close[0]:.2f}")
                self._exit_trade(reason="EOD_FLATTEN", exit_price=self.data1m.close[0])
            self.state = StrategyState.IDLE
            return

        # 2. Premarket Gates at 09:30 ET
        if not self.daily_gated and current_time >= datetime.time(9, 30):
            self._evaluate_premarket_gates()

        if self.daily_gated:
            return

        # 3. Open Position Management
        if self.state == StrategyState.IN_POSITION:
            self._manage_open_position()
            return

        # 4. Daily trade cap (Max 2 trades per day) and loss lockout
        if self.daily_trade_count >= 2 or self.had_loss_today:
            return

        # 5. Entry Window (09:35 - 11:00 ET)
        if self.p.entry_window_start <= current_time <= self.p.entry_window_end:
            if self.state == StrategyState.IDLE:
                self._check_confirmation()
            elif self.state in (StrategyState.ARMED_A, StrategyState.ARMED_B):
                self._check_retest_and_expiry()

    def _evaluate_premarket_gates(self):
        pmh = self.data1m.pmh[0]
        pml = self.data1m.pml[0]
        prior_close = self.data1m.prior_close[0]
        daily_atr = self.data1m.daily_atr[0]
        day_open = self.data1m.day_open[0] if hasattr(self.data1m, 'day_open') else self.data1m.open[0]

        pm_range = pmh - pml
        min_allowed_range = max(self.p.min_pm_range, self.p.min_pm_range_mult * daily_atr)

        if pm_range < min_allowed_range:
            self.daily_gated = True
            self.log(f"GATE: PM Range too tight ({pm_range:.2f} < {min_allowed_range:.2f}). Day skipped.")
            return

        if prior_close > 0:
            gap_pct = abs(day_open - prior_close) / prior_close
            if gap_pct > self.p.max_gap_pct:
                self.daily_gated = True
                self.log(f"GATE: Gap too large ({gap_pct*100:.2f}% > {self.p.max_gap_pct*100:.1f}%). Day skipped.")
                return

        self.daily_gated = False

    def _near_retest_level(self, close5m, vwap_val, ema9_1m, atr, is_long):
        """Return a nearer support when the confirmation is already extended."""
        if not self.p.enable_near_retest:
            return None
        pmh = self.data1m.pmh[0]
        pml = self.data1m.pml[0]
        original = pmh if is_long else pml
        extension = (close5m - original) if is_long else (original - close5m)
        if extension < self.p.near_retest_trigger_atr * atr:
            return None

        # Compute the 5-minute EMA without a backtrader indicator so its
        # minperiod does not suppress `next()` until 45 minutes into the day.
        closes = [
            float(self.data5m.close[-i])
            for i in range(min(len(self.data5m), 50) - 1, -1, -1)
        ]
        if closes:
            ema9_5m = closes[0]
            alpha = 2.0 / 10.0
            for value in closes[1:]:
                ema9_5m = alpha * value + (1.0 - alpha) * ema9_5m
        else:
            ema9_5m = 0.0

        candidates = []
        if is_long:
            for source, level in (
                ("VWAP", vwap_val),
                ("EMA9_1M", ema9_1m),
                ("EMA9_5M", ema9_5m),
                ("ORH", self.or_high),
            ):
                if level is not None and original + 1e-9 < level < close5m - 1e-9:
                    candidates.append((source, level))
            return max(candidates, key=lambda item: item[1]) if candidates else None

        for source, level in (
            ("VWAP", vwap_val),
            ("EMA9_1M", ema9_1m),
            ("EMA9_5M", ema9_5m),
            ("ORL", self.or_low),
        ):
            if level is not None and close5m + 1e-9 < level < original - 1e-9:
                candidates.append((source, level))
        return min(candidates, key=lambda item: item[1]) if candidates else None

    def _check_confirmation(self):
        atr = self.get_atr5m()
        buffer = max(0.02, self.p.buffer_mult * atr)

        close5m = self.data5m.close[0]
        pmh = self.data1m.pmh[0]
        pml = self.data1m.pml[0]
        vwap_val = self.vwap.vwap[0]
        ema9_val = self.ema9[0]

        # Relative-volume filter: the confirmation 5m candle must be backed by
        # more activity than the recent average. Passive until enough bars
        # exist, and deliberately not an indicator so it cannot delay next().
        if self.p.min_relative_volume > 0:
            try:
                vols = list(self.data5m.volume.get(size=min(21, len(self.data5m))))
            except Exception:
                vols = []
            if len(vols) >= 6:
                baseline_vols = vols[:-1]
                try:
                    times = list(self.data5m.datetime.get(size=len(vols)))
                    post_open = [
                        v
                        for t, v in zip(times[:-1], baseline_vols)
                        if t.time() >= datetime.time(10, 0)
                    ]
                except Exception:
                    post_open = []
                baseline_series = post_open if len(post_open) >= 3 else baseline_vols
                baseline = sum(baseline_series) / max(1, len(baseline_series))
                if baseline > 0 and (vols[-1] / baseline) < self.p.min_relative_volume:
                    return

        # Long Confirmation
        if close5m > pmh + buffer:
            # Direction filter: skip longs if short_only
            if self.p.direction_filter == 'short_only':
                return

            # Trend Filter: Price must be above VWAP and above 9 EMA
            if close5m < vwap_val or close5m < ema9_val:
                return  # Skip counter-trend breakouts

            level_key = ("LONG", round(pmh, 1))
            if level_key in self.traded_levels_today:
                return  # Anti-chop: already traded this level today

            self.direction = TradeDirection.LONG
            self.confirmation_price = close5m
            self.confirmation_high = float(self.data5m.high[0])
            self.confirmation_low = float(self.data5m.low[0])
            self.confirmation_5m_dt = self.data5m.datetime.datetime(0)
            self.last_continuation_5m_dt = None
            self.max_extension = close5m
            self.armed_time = self.data1m.datetime.datetime(0)
            self.armed_bars = 0

            # Confluence Check, or a nearer support after an extended breakout
            self.retest_level_source = "PM"
            near = self._near_retest_level(close5m, vwap_val, ema9_val, atr, True)
            if near is not None:
                source, level = near
                self.is_confluence_a_plus = False
                self.retest_level = level
                self.retest_level_source = source
                if source == "VWAP" and self.p.enable_type_b:
                    self.setup_type = SetupType.TYPE_B
                    self.state = StrategyState.ARMED_B
                else:
                    self.setup_type = SetupType.TYPE_A
                    self.state = StrategyState.ARMED_A
            else:
                vwap_diff = abs(vwap_val - pmh)
                if vwap_diff <= self.p.confluence_threshold:
                    self.is_confluence_a_plus = True
                    self.setup_type = SetupType.TYPE_A
                    self.retest_level = pmh
                    self.state = StrategyState.ARMED_A
                elif vwap_val > pmh and self.p.enable_type_b:
                    self.is_confluence_a_plus = False
                    self.setup_type = SetupType.TYPE_B
                    self.retest_level = vwap_val
                    self.state = StrategyState.ARMED_B
                elif not self.p.require_confluence_for_type_a:
                    self.is_confluence_a_plus = False
                    self.setup_type = SetupType.TYPE_A
                    self.retest_level = pmh
                    self.state = StrategyState.ARMED_A
                else:
                    return  # Skip standalone Type A without confluence

            self.setup_records.append({
                "time": self.armed_time,
                "direction": "LONG",
                "setup_type": "A_PLUS" if self.is_confluence_a_plus else self.setup_type.value,
                "level": self.retest_level,
                "level_source": self.retest_level_source,
                "confirmed": True,
                "retested": False
            })

        # Short Confirmation
        elif close5m < pml - buffer:
            # Direction filter: skip shorts if long_only
            if self.p.direction_filter == 'long_only':
                return

            # Trend Filter: Price must be below VWAP and below 9 EMA
            if close5m > vwap_val or close5m > ema9_val:
                return

            level_key = ("SHORT", round(pml, 1))
            if level_key in self.traded_levels_today:
                return

            self.direction = TradeDirection.SHORT
            self.confirmation_price = close5m
            self.confirmation_high = float(self.data5m.high[0])
            self.confirmation_low = float(self.data5m.low[0])
            self.confirmation_5m_dt = self.data5m.datetime.datetime(0)
            self.last_continuation_5m_dt = None
            self.min_extension = close5m
            self.armed_time = self.data1m.datetime.datetime(0)
            self.armed_bars = 0

            self.retest_level_source = "PM"
            near = self._near_retest_level(close5m, vwap_val, ema9_val, atr, False)
            if near is not None:
                source, level = near
                self.is_confluence_a_plus = False
                self.retest_level = level
                self.retest_level_source = source
                if source == "VWAP" and self.p.enable_type_b:
                    self.setup_type = SetupType.TYPE_B
                    self.state = StrategyState.ARMED_B
                else:
                    self.setup_type = SetupType.TYPE_A
                    self.state = StrategyState.ARMED_A
            else:
                vwap_diff = abs(vwap_val - pml)
                if vwap_diff <= self.p.confluence_threshold:
                    self.is_confluence_a_plus = True
                    self.setup_type = SetupType.TYPE_A
                    self.retest_level = pml
                    self.state = StrategyState.ARMED_A
                elif vwap_val < pml and self.p.enable_type_b:
                    self.is_confluence_a_plus = False
                    self.setup_type = SetupType.TYPE_B
                    self.retest_level = vwap_val
                    self.state = StrategyState.ARMED_B
                elif not self.p.require_confluence_for_type_a:
                    self.is_confluence_a_plus = False
                    self.setup_type = SetupType.TYPE_A
                    self.retest_level = pml
                    self.state = StrategyState.ARMED_A
                else:
                    return  # Skip standalone Type A without confluence

            self.setup_records.append({
                "time": self.armed_time,
                "direction": "SHORT",
                "setup_type": "A_PLUS" if self.is_confluence_a_plus else self.setup_type.value,
                "level": self.retest_level,
                "level_source": self.retest_level_source,
                "confirmed": True,
                "retested": False
            })

    def _check_continuation_entry(self):
        """Mirror the live trend-day continuation entry on completed 5m bars."""
        if not self.p.enable_continuation:
            return False
        if self.data5m is self.data1m or self.confirmation_5m_dt is None:
            return False

        dt5 = self.data5m.datetime.datetime(0)
        if dt5 <= self.confirmation_5m_dt:
            return False
        if self.last_continuation_5m_dt == dt5:
            return False
        self.last_continuation_5m_dt = dt5

        atr = self.get_atr5m()
        close5m = float(self.data5m.close[0])
        high5 = float(self.data5m.high[0])
        low5 = float(self.data5m.low[0])
        is_long = self.direction == TradeDirection.LONG
        trigger = self.confirmation_high if is_long else self.confirmation_low
        if trigger <= 0:
            return False

        distance = (close5m - trigger) if is_long else (trigger - close5m)
        if distance <= 1e-9:
            return False
        if (
            self.p.max_continuation_entry_atr > 0
            and distance > self.p.max_continuation_entry_atr * atr
        ):
            self.log(
                f"CONTINUATION SKIP: 5m close {close5m:.2f} is {distance:.2f} "
                f"beyond signal {'high' if is_long else 'low'} {trigger:.2f} "
                f"(> {self.p.max_continuation_entry_atr:.2f} x ATR)"
            )
            return False

        # A bar that actually touched the retest level must go through the
        # normal retest rules first. Continuation is only for the no-pullback
        # case.
        level = self.retest_level
        if is_long and level > 0 and low5 <= level + 1e-9:
            return False
        if not is_long and level > 0 and high5 >= level - 1e-9:
            return False

        if is_long:
            self.max_extension = max(self.max_extension, high5)
        else:
            self.min_extension = min(self.min_extension, low5)
        self.setup_type = SetupType.TYPE_C
        self.retest_level_source = "CONT"
        self.log(
            f"CONTINUATION {self.direction.value}: 5m close {close5m:.2f} "
            f"{'above' if is_long else 'below'} signal "
            f"{'high' if is_long else 'low'} {trigger:.2f} "
            f"({distance / atr:.2f}x ATR)"
        )
        self._execute_entry(
            fill_price=close5m,
            level=self.confirmation_low if is_long else self.confirmation_high,
            continuation=True,
        )
        return True

    def _check_retest_and_expiry(self):
        self.armed_bars += 1
        atr = self.get_atr5m()
        self._check_continuation_entry()
        if self.state not in (StrategyState.ARMED_A, StrategyState.ARMED_B):
            return
        defer_extension = False
        if (
            self.p.enable_continuation
            and self.data5m is not self.data1m
            and self.confirmation_5m_dt is not None
        ):
            defer_extension = (
                self.data5m.datetime.datetime(0) <= self.confirmation_5m_dt
            )
        tolerance = max(0.03, self.p.tolerance_mult * atr)

        low = self.data1m.low[0]
        high = self.data1m.high[0]
        close = self.data1m.close[0]
        target_level = self.vwap.vwap[0] if self.setup_type == SetupType.TYPE_B else self.retest_level

        if self.direction == TradeDirection.LONG:
            self.max_extension = max(self.max_extension, high)

            # Expiry: overextension measured from the confirmation close.
            extension_anchor = (
                self.confirmation_price if self.confirmation_price > 0 else target_level
            )
            if (
                not defer_extension
                and (self.max_extension - extension_anchor)
                >= self.p.max_extension_atr * atr
            ):
                self.state = StrategyState.IDLE
                return

            # Expiry: Time
            if self.armed_bars > self.p.expiry_bars:
                self.state = StrategyState.IDLE
                return

            # Room-to-Target Gate: Ensure target HOD is at least min_room_to_target_atr away
            room_to_target = self.max_extension - close
            if room_to_target < self.p.min_room_to_target_atr * atr:
                return  # Upside to HOD is cramped; wait or skip

            # Wick Retest Trigger: the wick must actually reach the level.
            penetration = target_level - low
            if (
                low <= target_level
                and 0.0 <= penetration <= min(tolerance, self.p.max_penetration)
                and self._retest_quality_ok(
                    target_level, low, high, close, atr, is_long=True
                )
            ):
                self._execute_entry(fill_price=close, level=target_level)

        elif self.direction == TradeDirection.SHORT:
            self.min_extension = min(self.min_extension, low)

            extension_anchor = (
                self.confirmation_price if self.confirmation_price > 0 else target_level
            )
            if (
                not defer_extension
                and (extension_anchor - self.min_extension)
                >= self.p.max_extension_atr * atr
            ):
                self.state = StrategyState.IDLE
                return

            if self.armed_bars > self.p.expiry_bars:
                self.state = StrategyState.IDLE
                return

            room_to_target = close - self.min_extension
            if room_to_target < self.p.min_room_to_target_atr * atr:
                return

            penetration = high - target_level
            if (
                high >= target_level
                and 0.0 <= penetration <= min(tolerance, self.p.max_penetration)
                and self._retest_quality_ok(
                    target_level, low, high, close, atr, is_long=False
                )
            ):
                self._execute_entry(fill_price=close, level=target_level)

    def _retest_quality_ok(self, level, low, high, close, atr, is_long):
        """Mirror the live rejection-buffer, candle-quality, and no-chase rules."""
        buffer = self.p.rejection_buffer_atr * atr
        distance = (close - level) if is_long else (level - close)
        if distance < buffer:
            self.log(
                f"WEAK RETEST: close {close:.2f} only {distance:.2f} beyond "
                f"{level:.2f} (need {buffer:.2f})"
            )
            return False

        if self.p.require_rejection_candle:
            candle_range = high - low
            if candle_range <= 0:
                return False
            if candle_range > self.p.max_retest_range_atr * atr:
                self.log(
                    f"WEAK RETEST: candle range {candle_range:.2f} > "
                    f"{self.p.max_retest_range_atr:.1f} x ATR"
                )
                return False
            close_pos = (close - low) / candle_range
            if is_long and close_pos < 0.66:
                self.log(f"WEAK RETEST: close in bottom {close_pos*100:.0f}%")
                return False
            if not is_long and close_pos > 0.34:
                self.log(f"WEAK RETEST: close in top {close_pos*100:.0f}%")
                return False

        if (
            self.p.max_entry_distance_atr > 0
            and distance > self.p.max_entry_distance_atr * atr
        ):
            self.log(
                f"NO CHASE: close {distance:.2f} beyond {level:.2f} "
                f"(> {self.p.max_entry_distance_atr:.2f} x ATR)"
            )
            return False
        return True

    def _execute_entry(
        self, fill_price: float, level: float, continuation: bool = False
    ):
        atr = self.get_atr5m()
        pm_range = max(0.50, self.data1m.pmh[0] - self.data1m.pml[0])
        if continuation:
            self.setup_type = SetupType.TYPE_C

        if self.direction == TradeDirection.LONG:
            structural_stop = (
                level - self.p.initial_stop_buffer if level > 0 else None
            )
            vol_stop = (
                fill_price - self.p.continuation_stop_atr * atr
                if continuation
                else None
            )
            if continuation and vol_stop is not None:
                stop_price = max(
                    [s for s in (structural_stop, vol_stop) if s is not None]
                )
                if stop_price >= fill_price:
                    stop_price = vol_stop
            else:
                stop_price = (
                    structural_stop if structural_stop is not None else vol_stop
                )
            if stop_price is None or stop_price >= fill_price:
                stop_price = fill_price - max(0.5 * atr, 0.20)
            target_t1 = max(self.max_extension, fill_price)
            if continuation:
                target_t1 = self.max_extension + 0.5 * pm_range
        else:
            structural_stop = (
                level + self.p.initial_stop_buffer if level > 0 else None
            )
            vol_stop = (
                fill_price + self.p.continuation_stop_atr * atr
                if continuation
                else None
            )
            if continuation and vol_stop is not None:
                stop_price = min(
                    [s for s in (structural_stop, vol_stop) if s is not None]
                )
                if stop_price <= fill_price:
                    stop_price = vol_stop
            else:
                stop_price = (
                    structural_stop if structural_stop is not None else vol_stop
                )
            if stop_price is None or stop_price <= fill_price:
                stop_price = fill_price + max(0.5 * atr, 0.20)
            target_t1 = min(self.min_extension, fill_price)
            if continuation:
                base = self.min_extension if self.min_extension > 0 else fill_price
                target_t1 = base - 0.5 * pm_range

        stop_distance = abs(fill_price - stop_price)
        risk_points = max(
            self.p.hard_stop_atr * atr,
            stop_distance + self.p.hard_stop_wick_buffer,
            self.p.min_risk_points,
        )
        hard_stop_price = (
            round(fill_price - risk_points, 2)
            if self.direction == TradeDirection.LONG
            else round(fill_price + risk_points, 2)
        )

        # A continuation starts near the HOD/LOD. Keep the measured
        # HOD + 0.5 x premarket-range target when it pays at least 1.5R;
        # otherwise extend T1 to the minimum 1.5R distance.
        if continuation and self.p.min_t1_r > 0:
            min_t1_distance = self.p.min_t1_r * risk_points
            if self.direction == TradeDirection.LONG:
                target_t1 = max(target_t1, fill_price + min_t1_distance)
            else:
                target_t1 = min(target_t1, fill_price - min_t1_distance)

        # T1 must pay for the real risk. If the session HOD/LOD is closer than
        # min_t1_r x R, skip the trade instead of entering negative geometry.
        t1_distance = abs(target_t1 - fill_price)
        if self.p.min_t1_r > 0 and t1_distance < self.p.min_t1_r * risk_points:
            self.log(
                f"SKIP: T1 {target_t1:.2f} is only "
                f"{t1_distance / risk_points:.2f}R from entry "
                f"(need {self.p.min_t1_r:.2f}R; R={risk_points:.2f})"
            )
            self.state = StrategyState.IDLE
            return

        # Keep the spec's 0.5 x premarket-range extension when it is in a sane
        # 2-3R band; otherwise clamp it.
        spec_t2 = (
            target_t1 + 0.5 * pm_range
            if self.direction == TradeDirection.LONG
            else target_t1 - 0.5 * pm_range
        )
        t2_distance = abs(spec_t2 - fill_price)
        if self.p.t2_min_r > 0:
            t2_distance = max(t2_distance, self.p.t2_min_r * risk_points)
        if self.p.t2_max_r > 0:
            t2_distance = min(t2_distance, self.p.t2_max_r * risk_points)
        target_t2 = (
            fill_price + t2_distance
            if self.direction == TradeDirection.LONG
            else fill_price - t2_distance
        )

        delta = self.options_model.contract_delta
        if self.p.risk_budget > 0:
            per_contract = max(1.0, risk_points * 100.0 * delta)
            qty = int(math.floor(self.p.risk_budget / per_contract))
            if qty < 1:
                self.log(
                    f"SKIP: one contract risks ${per_contract:.2f}, above the "
                    f"${self.p.risk_budget:.2f} budget"
                )
                self.state = StrategyState.IDLE
                return
            qty = min(int(self.p.max_contracts), qty)
        else:
            qty = self.p.contracts

        self.entry_time = self.data1m.datetime.datetime(0)
        self.entry_price = fill_price
        self.t1_hit = False
        self.active_contracts = qty
        self.contracts_open = qty
        self.trimmed_contracts = 0
        self.trim_pnl_banked = 0.0
        self.trim_time = None
        self.t2_trail_active = False
        self.t2_trail_best = 0.0
        self.stop_price = round(stop_price, 2)
        self.initial_stop_price = self.stop_price
        self.initial_risk_points = round(risk_points, 2)
        self.hard_stop_price = hard_stop_price
        self.planned_risk_dollars = round(risk_points * 100.0 * delta * qty, 2)
        self.target_hod_lod = round(target_t1, 2)
        self.target_t2 = round(target_t2, 2)
        self.mfe_points = 0.0
        self.mae_points = 0.0

        if self.direction == TradeDirection.LONG:
            self.buy(size=qty)
            self.log(
                f"BUY ENTRY at {fill_price:.2f} | Qty {qty} | Stop "
                f"{self.stop_price:.2f} | Hard 1R {self.hard_stop_price:.2f} "
                f"(R={risk_points:.2f}, risk=${self.planned_risk_dollars:.0f}) | "
                f"T1 {self.target_hod_lod:.2f} | T2 {self.target_t2:.2f}"
            )
            self.traded_levels_today.add(("LONG", round(level, 1)))
        else:
            self.sell(size=qty)
            self.log(
                f"SELL ENTRY at {fill_price:.2f} | Qty {qty} | Stop "
                f"{self.stop_price:.2f} | Hard 1R {self.hard_stop_price:.2f} "
                f"(R={risk_points:.2f}, risk=${self.planned_risk_dollars:.0f}) | "
                f"T1 {self.target_hod_lod:.2f} | T2 {self.target_t2:.2f}"
            )
            self.traded_levels_today.add(("SHORT", round(level, 1)))

        if self.setup_records:
            self.setup_records[-1]["retested"] = True

        self.state = StrategyState.IN_POSITION
        self.daily_trade_count += 1

    def _manage_open_position(self):
        close5m = self.data5m.close[0]
        current_price = self.data1m.close[0]
        current_time = self.data1m.datetime.datetime(0)
        atr = self.get_atr5m()
        hold_minutes = (current_time - self.entry_time).total_seconds() / 60.0

        # 0. Max Loss Per Trade Cap (risk management)
        if self.p.max_loss_per_trade > 0:
            if self.direction == TradeDirection.LONG:
                unrealized_pts = current_price - self.entry_price
            else:
                unrealized_pts = self.entry_price - current_price
            # Rough option PnL estimate
            unrealized_option = unrealized_pts * 100.0 * self.options_model.contract_delta * self.contracts_open
            if unrealized_option <= -self.p.max_loss_per_trade:
                self.log(f"MAX LOSS CAP EXIT (${self.p.max_loss_per_trade}) at {current_price:.2f}")
                self._exit_trade(reason="MAX_LOSS_CAP", exit_price=current_price)
                return

        # 0b. Optional theta/time exit. Disabled by default: the report's
        # holding rule is "trail the runner", not a 30-minute forced exit.
        if self.p.max_hold_minutes > 0 and hold_minutes >= self.p.max_hold_minutes:
            self.log(f"MAX HOLD TIME EXIT ({self.p.max_hold_minutes}min) at {current_price:.2f}")
            self._exit_trade(reason="MAX_HOLD_TIME", exit_price=current_price)
            return

        bar_high = self.data1m.high[0]
        bar_low = self.data1m.low[0]

        # Track excursions before any exit so the journal records what the
        # trade actually offered.
        if self.direction == TradeDirection.LONG:
            self.mfe_points = max(
                self.mfe_points, max(0.0, bar_high - self.entry_price)
            )
            self.mae_points = max(
                self.mae_points, max(0.0, self.entry_price - bar_low)
            )
        else:
            self.mfe_points = max(
                self.mfe_points, max(0.0, self.entry_price - bar_low)
            )
            self.mae_points = max(
                self.mae_points, max(0.0, bar_high - self.entry_price)
            )

        if self.direction == TradeDirection.LONG:
            # Hard 1R capital-protection stop, disabled after T1.
            if (
                not self.t1_hit
                and self.hard_stop_price > 0
                and self.hard_stop_price < self.stop_price - 1e-9
                and bar_low <= self.hard_stop_price
            ):
                self.log(
                    f"HARD STOP 1R at {self.hard_stop_price:.2f} "
                    f"(planned risk ${self.planned_risk_dollars:.0f})"
                )
                self._exit_trade(reason="HARD_STOP", exit_price=self.hard_stop_price)
                return

            # Backup invalidation: intrabar blow-through beyond the stop.
            if bar_low <= self.stop_price - self.p.blowthrough_atr * atr:
                self.log(f"BLOWTHROUGH EXIT at {current_price:.2f} (stop {self.stop_price:.2f})")
                self._exit_trade(reason="BLOWTHROUGH_STOP", exit_price=current_price)
                return

            # Pre-T1: use the completed 5-minute close; wicks do not stop out.
            # Post-T1 (runner): use the 1-minute close for a tighter trail.
            if not self.t1_hit:
                if close5m < self.stop_price:
                    self.log(f"STOP EXIT: 5-min close {close5m:.2f} under stop {self.stop_price:.2f}")
                    self._exit_trade(reason="5M_CLOSE_STOP", exit_price=current_price)
                    return
            else:
                if current_price < self.stop_price:
                    self.log(f"RUNNER STOP: price {current_price:.2f} under trail {self.stop_price:.2f}")
                    self._exit_trade(
                        reason=(
                            "T2_TRAIL_STOP"
                            if self.t2_trail_active
                            else "TRAIL_STOP"
                        ),
                        exit_price=current_price,
                    )
                    return

            # 1. Take Profit 1: trim the configured fraction on the first print of the HOD.
            if not self.t1_hit and bar_high >= self.target_hod_lod:
                t1_price = self.target_hod_lod
                self.t1_hit = True
                contracts_before = self.contracts_open
                trim_size = max(
                    1, int(round(contracts_before * self.p.t1_trim_fraction))
                )
                trim_size = min(trim_size, max(0, contracts_before - 1))
                if trim_size > 0:
                    pts_t1 = t1_price - self.entry_price
                    res_t1 = self.options_model.calculate_option_pnl(
                        pts_t1, hold_minutes, is_winner=True, contracts=trim_size
                    )
                    self.trim_pnl_banked += res_t1["net_pnl"]
                    self.trimmed_contracts += trim_size
                    self.contracts_open -= trim_size
                    self.trim_time = current_time
                    self.log(
                        f"TRIM {trim_size}/{contracts_before} BANKED at "
                        f"{t1_price:.2f} (+${res_t1['net_pnl']:.2f})! "
                        f"Stop -> Breakeven {self.entry_price:.2f}"
                    )
                self.stop_price = self.entry_price  # Move to breakeven

            # 2. Take Profit 2: close the runner on the extension target. If
            # the T2 bar closes beyond the target, momentum is still with the
            # trade and the target becomes a trailing take-profit instead.
            if self.t1_hit and self.t2_trail_active:
                self._update_t2_trail(bar_high, bar_low, atr, is_long=True)
            elif self.t1_hit and bar_high >= self.target_t2:
                if self.p.enable_t2_trail and self._t2_trail_momentum(
                    current_price, atr, is_long=True
                ):
                    self._activate_t2_trail(bar_high, bar_low, atr, is_long=True)
                else:
                    self.log(f"T2 TARGET HIT at {self.target_t2:.2f}! Closing remainder.")
                    self._exit_trade(reason="T2_TARGET_HIT", exit_price=self.target_t2)
                return

            # 3. Runner trailing: under the prior 5-min low, never below breakeven.
            if self.t1_hit and not self.t2_trail_active:
                trail_level = max(self.data5m.low[0] - 0.03, self.entry_price)
                if trail_level > self.stop_price:
                    self.stop_price = trail_level

        elif self.direction == TradeDirection.SHORT:
            # Hard 1R capital-protection stop, disabled after T1.
            if (
                not self.t1_hit
                and self.hard_stop_price > 0
                and self.hard_stop_price > self.stop_price + 1e-9
                and bar_high >= self.hard_stop_price
            ):
                self.log(
                    f"HARD STOP 1R at {self.hard_stop_price:.2f} "
                    f"(planned risk ${self.planned_risk_dollars:.0f})"
                )
                self._exit_trade(reason="HARD_STOP", exit_price=self.hard_stop_price)
                return

            if bar_high >= self.stop_price + self.p.blowthrough_atr * atr:
                self.log(f"BLOWTHROUGH EXIT at {current_price:.2f} (stop {self.stop_price:.2f})")
                self._exit_trade(reason="BLOWTHROUGH_STOP", exit_price=current_price)
                return

            if not self.t1_hit:
                if close5m > self.stop_price:
                    self.log(f"STOP EXIT: 5-min close {close5m:.2f} over stop {self.stop_price:.2f}")
                    self._exit_trade(reason="5M_CLOSE_STOP", exit_price=current_price)
                    return
            else:
                if current_price > self.stop_price:
                    self.log(f"RUNNER STOP: price {current_price:.2f} over trail {self.stop_price:.2f}")
                    self._exit_trade(
                        reason=(
                            "T2_TRAIL_STOP"
                            if self.t2_trail_active
                            else "TRAIL_STOP"
                        ),
                        exit_price=current_price,
                    )
                    return

            if not self.t1_hit and bar_low <= self.target_hod_lod:
                t1_price = self.target_hod_lod
                self.t1_hit = True
                contracts_before = self.contracts_open
                trim_size = max(
                    1, int(round(contracts_before * self.p.t1_trim_fraction))
                )
                trim_size = min(trim_size, max(0, contracts_before - 1))
                if trim_size > 0:
                    pts_t1 = self.entry_price - t1_price
                    res_t1 = self.options_model.calculate_option_pnl(
                        pts_t1, hold_minutes, is_winner=True, contracts=trim_size
                    )
                    self.trim_pnl_banked += res_t1["net_pnl"]
                    self.trimmed_contracts += trim_size
                    self.contracts_open -= trim_size
                    self.trim_time = current_time
                    self.log(
                        f"TRIM {trim_size}/{contracts_before} BANKED at "
                        f"{t1_price:.2f} (+${res_t1['net_pnl']:.2f})! "
                        f"Stop -> Breakeven {self.entry_price:.2f}"
                    )
                self.stop_price = self.entry_price

            if self.t1_hit and self.t2_trail_active:
                self._update_t2_trail(bar_high, bar_low, atr, is_long=False)
            elif self.t1_hit and bar_low <= self.target_t2:
                if self.p.enable_t2_trail and self._t2_trail_momentum(
                    current_price, atr, is_long=False
                ):
                    self._activate_t2_trail(bar_high, bar_low, atr, is_long=False)
                else:
                    self.log(f"T2 TARGET HIT at {self.target_t2:.2f}! Closing remainder.")
                    self._exit_trade(reason="T2_TARGET_HIT", exit_price=self.target_t2)
                return

            if self.t1_hit and not self.t2_trail_active:
                trail_level = min(self.data5m.high[0] + 0.03, self.entry_price)
                if trail_level < self.stop_price:
                    self.stop_price = trail_level

    def _exit_trade(self, reason: str, exit_price: float):
        exit_time = self.data1m.datetime.datetime(0)
        self.close()

        if self.direction == TradeDirection.LONG:
            pts_runner = exit_price - self.entry_price
        else:
            pts_runner = self.entry_price - exit_price

        hold_time_minutes = (exit_time - self.entry_time).total_seconds() / 60.0

        # Calculate runner PnL (for remaining open contracts)
        runner_contracts = self.contracts_open
        if runner_contracts > 0:
            is_winner_runner = pts_runner > 0.0
            res_runner = self.options_model.calculate_option_pnl(
                underlying_pnl_points=pts_runner,
                hold_time_minutes=hold_time_minutes,
                is_winner=is_winner_runner,
                contracts=runner_contracts
            )
            runner_net_pnl = res_runner["net_pnl"]
            runner_gross_pnl = res_runner["gross_pnl"]
            runner_friction = res_runner["total_friction"]
        else:
            runner_net_pnl = 0.0
            runner_gross_pnl = 0.0
            runner_friction = 0.0

        # Total trade net PnL = banked trim PnL + runner net PnL
        total_net_pnl = self.trim_pnl_banked + runner_net_pnl
        total_gross_pnl = runner_gross_pnl  # approximate
        total_friction = runner_friction
        is_overall_winner = total_net_pnl > 0.0

        setup_label = "A_PLUS_CONFLUENCE" if self.is_confluence_a_plus else self.setup_type.value
        setup_failed = reason in (
            "5M_CLOSE_STOP",
            "BLOWTHROUGH_STOP",
            "HARD_STOP",
            "MAX_LOSS_CAP",
            "STOP_LOSS",
        )

        # R-multiple uses the real dollar risk captured at entry, never the
        # post-trim breakeven or trailing stop.
        initial_stop = self.initial_stop_price or self.stop_price
        initial_stop_dist = abs(self.entry_price - initial_stop)
        planned_risk = self.planned_risk_dollars or (
            (self.initial_risk_points or initial_stop_dist)
            * 100.0
            * self.options_model.contract_delta
            * (self.active_contracts or self.p.contracts)
        )
        r_multiple = (total_net_pnl / planned_risk) if planned_risk > 0 else 0.0

        record = {
            "date": exit_time.date(),
            "entry_time": self.entry_time,
            "exit_time": exit_time,
            "direction": self.direction.value,
            "setup_type": setup_label,
            "entry_price": self.entry_price,
            "exit_price": exit_price,
            "contracts": self.active_contracts or self.p.contracts,
            "initial_stop_price": round(initial_stop, 2),
            "hard_stop_price": round(self.hard_stop_price, 2),
            "initial_risk_points": round(self.initial_risk_points, 2),
            "planned_risk_dollars": round(planned_risk, 2),
            "final_stop_price": round(self.stop_price, 2),
            "underlying_points": pts_runner,
            "mfe_points": round(self.mfe_points, 2),
            "mae_points": round(self.mae_points, 2),
            "hold_minutes": round(hold_time_minutes, 1),
            "is_winner": is_overall_winner,
            "setup_failed": setup_failed,
            "t1_hit": self.t1_hit,
            "exit_reason": reason,
            "banked_trim_pnl": round(self.trim_pnl_banked, 2),
            "runner_net_pnl": round(runner_net_pnl, 2),
            "option_net_pnl": round(total_net_pnl, 2),
            "total_friction": round(total_friction, 2),
            "r_multiple": round(r_multiple, 2),
        }
        self.trade_records.append(record)

        # Match live discipline: a negative total or a failed setup (stopped
        # out) locks out the rest of the session, even if a trim left the
        # trade net positive.
        if total_net_pnl < 0 or setup_failed:
            self.had_loss_today = True
            self.log("LOSS LOCKOUT: no further entries today")

        self.state = StrategyState.IDLE
        self.contracts_open = 0
        self.trimmed_contracts = 0
        self.trim_pnl_banked = 0.0
        self.active_contracts = 0
        self.hard_stop_price = 0.0
        self.initial_risk_points = 0.0
        self.planned_risk_dollars = 0.0
        self.mfe_points = 0.0
        self.mae_points = 0.0

        self.log(f"TRADE CLOSED [{reason}]: Total Net=${total_net_pnl:.2f} (Trim=${record['banked_trim_pnl']} + Runner=${record['runner_net_pnl']}) | R={record['r_multiple']}R")
