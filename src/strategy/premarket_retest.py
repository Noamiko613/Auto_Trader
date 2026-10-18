import datetime
import backtrader as bt
from ..indicators.session_vwap import SessionVWAP
from .state_machine import StrategyState, SetupType, TradeDirection
from ..execution.options_model import OptionsFrictionModel, FrictionScenario


class PremarketRetestStrategy(bt.Strategy):
    """
    Premarket Retest Strategy based on the Automation Report specification:
    - R0: 1-min & 5-min bars, SPY/QQQ.
    - R1: 09:30 premarket gates (range gate, gap gate).
    - R2/R3: Confirmation & Retest triggers with A+ Confluence, Type A, and Type B.
    - R5: Synthetic stop on underlying 5-min close, 50% trim at prior HOD/LOD, trailing stop on runner.
    - R6: Time window 09:35 - 11:00 ET, forced flat at 15:30 ET.
    - Options PnL & friction modeled per trade.
    """
    params = (
        ('enable_type_b', True),
        ('min_pm_range', 0.50),          # Range gate: PM range >= $0.50 per report §4 F2
        ('min_pm_range_mult', 0.0),      # Optional ATR multiplier
        ('max_gap_pct', 0.01),           # Gap gate: skip if |gap| > 1.0%
        ('confluence_threshold', 0.15),  # Distance between PM level and VWAP to qualify as A+ setup
        ('buffer_mult', 0.1),            # Confirmation buffer: max(0.02, buffer_mult * 5m ATR)
        ('tolerance_mult', 0.15),        # Retest touch tolerance: max(0.03, tolerance_mult * 5m ATR)
        ('max_penetration', 0.10),       # Max allowed wick penetration through level ($0.10)
        ('max_extension_atr', 1.0),      # Setup voids if price extends > 1.0 * ATR without retest
        ('expiry_bars', 12),             # Setup voids if 12 bars (60 min) pass without retest
        ('entry_window_start', datetime.time(9, 35)),
        ('entry_window_end', datetime.time(11, 0)),
        ('eod_flatten_time', datetime.time(15, 30)),
        ('cooldown_minutes', 30),
        ('contracts', 1),
        ('friction_scenario', FrictionScenario.MID),
        ('print_log', False),
    )

    def __init__(self):
        # Data feeds: data0 is 1-minute, data1 is 5-minute resampled (if available)
        self.data1m = self.datas[0]
        self.data5m = self.datas[1] if len(self.datas) > 1 else self.datas[0]

        # Indicators
        self.vwap = SessionVWAP(self.data1m, session_start=datetime.time(9, 30))
        self.ema9 = bt.indicators.EMA(self.data1m, period=9)

        # Execution / Options model
        self.options_model = OptionsFrictionModel(scenario=self.p.friction_scenario)

        # Strategy State Tracking
        self.state = StrategyState.IDLE
        self.setup_type = None
        self.direction = None
        self.retest_level = 0.0
        self.armed_time = None
        self.armed_bars = 0
        self.confirmation_price = 0.0
        self.max_extension = 0.0
        self.min_extension = 0.0
        self.is_confluence_a_plus = False

        # Daily Session Tracking
        self.current_date = None
        self.daily_gated = False
        self.daily_trade_count = 0
        self.last_loss_time = None

        # Position tracking
        self.entry_time = None
        self.entry_price = 0.0
        self.t1_hit = False
        self.target_hod_lod = 0.0
        self.stop_price = 0.0

        # Detailed Trade & Setup Logs for Performance Analysis
        self.trade_records = []
        self.setup_records = []

    def log(self, text, dt=None):
        if self.p.print_log:
            dt = dt or self.data1m.datetime.datetime(0)
            print(f"[{dt}] {text}")

    def get_atr5m(self):
        """Returns 5-minute ATR from feed or fallback."""
        if hasattr(self.data1m, 'atr5m') and len(self.data1m.atr5m) > 0 and self.data1m.atr5m[0] > 0:
            return float(self.data1m.atr5m[0])
        return 0.50

    def next(self):
        current_dt = self.data1m.datetime.datetime(0)
        current_date = current_dt.date()
        current_time = current_dt.time()

        # Handle daily reset at the start of a new trading day
        if self.current_date != current_date:
            self.current_date = current_date
            self.daily_gated = False
            self.daily_trade_count = 0
            self.state = StrategyState.IDLE
            self.last_loss_time = None

        # 1. End of Day Flatten (15:30 ET)
        if current_time >= self.p.eod_flatten_time:
            if self.position.size != 0:
                self.log(f"FORCED EOD FLATTEN at {self.data1m.close[0]:.2f}")
                self._exit_trade(reason="EOD_FLATTEN", exit_price=self.data1m.close[0])
            self.state = StrategyState.IDLE
            return

        # 2. Check 09:30 Premarket Gates once at/after 09:30
        if not self.daily_gated and current_time >= datetime.time(9, 30):
            self._evaluate_premarket_gates()

        if self.daily_gated:
            return

        # 3. Position Management (Stop loss, T1 trims, runner trail)
        if self.state == StrategyState.IN_POSITION:
            self._manage_open_position()
            return

        # 4. Cooldown Check
        if self.last_loss_time:
            elapsed = (current_dt - self.last_loss_time).total_seconds() / 60.0
            if elapsed < self.p.cooldown_minutes:
                return
            else:
                self.last_loss_time = None

        # 5. Check Daily Trade Limit (Max 2 trades/day)
        if self.daily_trade_count >= 2:
            return

        # 6. Setup Confirmation (Only during entry window: 09:35 - 11:00 ET)
        if self.p.entry_window_start <= current_time <= self.p.entry_window_end:
            if self.state == StrategyState.IDLE:
                self._check_confirmation()
            elif self.state in (StrategyState.ARMED_A, StrategyState.ARMED_B):
                self._check_retest_and_expiry()

    def _evaluate_premarket_gates(self):
        """Evaluates R1 premarket range gate and gap gate."""
        pmh = self.data1m.pmh[0]
        pml = self.data1m.pml[0]
        prior_close = self.data1m.prior_close[0]
        daily_atr = self.data1m.daily_atr[0]
        day_open = self.data1m.day_open[0] if hasattr(self.data1m, 'day_open') else self.data1m.open[0]

        pm_range = pmh - pml
        min_allowed_range = max(self.p.min_pm_range, self.p.min_pm_range_mult * daily_atr)

        # Range Gate check
        if pm_range < min_allowed_range:
            self.daily_gated = True
            self.log(f"GATE: PM Range too tight ({pm_range:.2f} < {min_allowed_range:.2f}). Day skipped.")
            return

        # Gap Gate check (|gap| <= 1.0%)
        if prior_close > 0:
            gap_pct = abs(day_open - prior_close) / prior_close
            if gap_pct > self.p.max_gap_pct:
                self.daily_gated = True
                self.log(f"GATE: Gap too large ({gap_pct*100:.2f}% > {self.p.max_gap_pct*100:.1f}%). Day skipped.")
                return

        self.daily_gated = False

    def _check_confirmation(self):
        """
        Evaluates closes beyond PMH/PML for breakout confirmation.
        Determines setup type: A+ Confluence, Type A, or Type B.
        """
        atr = self.get_atr5m()
        buffer = max(0.02, self.p.buffer_mult * atr)

        close5m = self.data5m.close[0]
        pmh = self.data1m.pmh[0]
        pml = self.data1m.pml[0]
        vwap_val = self.vwap.vwap[0]

        # Long Confirmation: 5-min close > PMH + buffer
        if close5m > pmh + buffer:
            self.direction = TradeDirection.LONG
            self.confirmation_price = close5m
            self.max_extension = close5m
            self.armed_time = self.data1m.datetime.datetime(0)
            self.armed_bars = 0

            # Confluence check: Is VWAP right at PMH?
            vwap_diff = abs(vwap_val - pmh)
            if vwap_diff <= self.p.confluence_threshold:
                self.is_confluence_a_plus = True
                self.setup_type = SetupType.TYPE_A
                self.retest_level = pmh
                self.state = StrategyState.ARMED_A
                self.log(f"ARMED A+ CONFLUENCE (LONG): PMH={pmh:.2f}, VWAP={vwap_val:.2f}")
            elif vwap_val > pmh and self.p.enable_type_b:
                self.is_confluence_a_plus = False
                self.setup_type = SetupType.TYPE_B
                self.retest_level = vwap_val
                self.state = StrategyState.ARMED_B
                self.log(f"ARMED TYPE B (LONG): Break over PMH, VWAP > PMH, Level={vwap_val:.2f}")
            else:
                self.is_confluence_a_plus = False
                self.setup_type = SetupType.TYPE_A
                self.retest_level = pmh
                self.state = StrategyState.ARMED_A
                self.log(f"ARMED TYPE A (LONG): Break over PMH={pmh:.2f}")

            self.setup_records.append({
                "time": self.armed_time,
                "direction": "LONG",
                "setup_type": "A_PLUS" if self.is_confluence_a_plus else self.setup_type.value,
                "level": self.retest_level,
                "confirmed": True,
                "retested": False
            })

        # Short Confirmation: 5-min close < PML - buffer
        elif close5m < pml - buffer:
            self.direction = TradeDirection.SHORT
            self.confirmation_price = close5m
            self.min_extension = close5m
            self.armed_time = self.data1m.datetime.datetime(0)
            self.armed_bars = 0

            # Confluence check: Is VWAP right at PML?
            vwap_diff = abs(vwap_val - pml)
            if vwap_diff <= self.p.confluence_threshold:
                self.is_confluence_a_plus = True
                self.setup_type = SetupType.TYPE_A
                self.retest_level = pml
                self.state = StrategyState.ARMED_A
                self.log(f"ARMED A+ CONFLUENCE (SHORT): PML={pml:.2f}, VWAP={vwap_val:.2f}")
            elif vwap_val < pml and self.p.enable_type_b:
                self.is_confluence_a_plus = False
                self.setup_type = SetupType.TYPE_B
                self.retest_level = vwap_val
                self.state = StrategyState.ARMED_B
                self.log(f"ARMED TYPE B (SHORT): Break under PML, VWAP < PML, Level={vwap_val:.2f}")
            else:
                self.is_confluence_a_plus = False
                self.setup_type = SetupType.TYPE_A
                self.retest_level = pml
                self.state = StrategyState.ARMED_A
                self.log(f"ARMED TYPE A (SHORT): Break under PML={pml:.2f}")

            self.setup_records.append({
                "time": self.armed_time,
                "direction": "SHORT",
                "setup_type": "A_PLUS" if self.is_confluence_a_plus else self.setup_type.value,
                "level": self.retest_level,
                "confirmed": True,
                "retested": False
            })

    def _check_retest_and_expiry(self):
        """
        Monitors 1-min bars for the wick retest touch and enforces setup expiry rules.
        """
        self.armed_bars += 1
        atr = self.get_atr5m()
        tolerance = max(0.03, self.p.tolerance_mult * atr)

        low = self.data1m.low[0]
        high = self.data1m.high[0]
        close = self.data1m.close[0]

        target_level = self.vwap.vwap[0] if self.setup_type == SetupType.TYPE_B else self.retest_level

        if self.direction == TradeDirection.LONG:
            self.max_extension = max(self.max_extension, high)
            
            # Expiry 1: Overextension without retest (chasing banned)
            if (self.max_extension - target_level) >= self.p.max_extension_atr * atr:
                self.log(f"SETUP VOID: Overextended (+{self.max_extension - target_level:.2f} >= 1.0 ATR).")
                self.state = StrategyState.IDLE
                return

            # Expiry 2: Elapsed time > expiry_bars
            if self.armed_bars > self.p.expiry_bars:
                self.log("SETUP VOID: Timed out waiting for retest.")
                self.state = StrategyState.IDLE
                return

            # Wick Retest Trigger
            penetration = target_level - low
            if (target_level - low) <= tolerance and penetration <= self.p.max_penetration and close >= target_level:
                self._execute_entry(fill_price=close, level=target_level)

        elif self.direction == TradeDirection.SHORT:
            self.min_extension = min(self.min_extension, low)

            # Expiry 1: Overextension
            if (target_level - self.min_extension) >= self.p.max_extension_atr * atr:
                self.log(f"SETUP VOID: Overextended (-{target_level - self.min_extension:.2f} >= 1.0 ATR).")
                self.state = StrategyState.IDLE
                return

            # Expiry 2: Elapsed time
            if self.armed_bars > self.p.expiry_bars:
                self.log("SETUP VOID: Timed out waiting for retest.")
                self.state = StrategyState.IDLE
                return

            # Wick Retest Trigger
            penetration = high - target_level
            if (high - target_level) <= tolerance and penetration <= self.p.max_penetration and close <= target_level:
                self._execute_entry(fill_price=close, level=target_level)

    def _execute_entry(self, fill_price: float, level: float):
        """Executes trade entry and initial position setup."""
        self.entry_time = self.data1m.datetime.datetime(0)
        self.entry_price = fill_price
        self.stop_price = level
        self.t1_hit = False

        if self.direction == TradeDirection.LONG:
            self.target_hod_lod = self.max_extension
            self.buy(size=self.p.contracts)
            self.log(f"BUY ENTRY at {fill_price:.2f} | Level: {level:.2f} | Target HOD: {self.target_hod_lod:.2f}")
        else:
            self.target_hod_lod = self.min_extension
            self.sell(size=self.p.contracts)
            self.log(f"SELL ENTRY at {fill_price:.2f} | Level: {level:.2f} | Target LOD: {self.target_hod_lod:.2f}")

        if self.setup_records:
            self.setup_records[-1]["retested"] = True

        self.state = StrategyState.IN_POSITION
        self.daily_trade_count += 1

    def _manage_open_position(self):
        """
        Manages stops and targets:
        - Primary exit: 5-minute close back through entry level.
        - Catastrophe exit: intrabar excursion > 0.5 * ATR through level.
        - T1 trim (50%): at prior HOD/LOD print -> move stop to breakeven.
        - Runner trailing: trail stop along prior low / 9 EMA.
        """
        close5m = self.data5m.close[0]
        current_price = self.data1m.close[0]
        atr = self.get_atr5m()

        if self.direction == TradeDirection.LONG:
            # Emergency gap stop
            if (self.stop_price - current_price) > 0.5 * atr:
                self.log(f"CATASTROPHE EXIT: Intrabar break > 0.5 ATR at {current_price:.2f}")
                self._exit_trade(reason="CATASTROPHE_STOP", exit_price=current_price)
                return

            # Primary Stop: 5-minute bar closed back under stop level
            if close5m < self.stop_price:
                self.log(f"STOP EXIT: 5-min close {close5m:.2f} under level {self.stop_price:.2f}")
                self._exit_trade(reason="5M_CLOSE_STOP", exit_price=current_price)
                return

            # Target 1 check: Prior HOD reached
            if not self.t1_hit and current_price >= self.target_hod_lod:
                self.t1_hit = True
                self.stop_price = self.entry_price
                self.log(f"T1 TARGET HIT at {current_price:.2f}! Stop moved to Breakeven {self.stop_price:.2f}")

            # Runner trail (if T1 already hit)
            if self.t1_hit:
                trail_level = max(self.data1m.low[-1], self.ema9[0] - 0.05)
                if trail_level > self.stop_price:
                    self.stop_price = trail_level

        elif self.direction == TradeDirection.SHORT:
            # Emergency gap stop
            if (current_price - self.stop_price) > 0.5 * atr:
                self.log(f"CATASTROPHE EXIT: Intrabar break > 0.5 ATR at {current_price:.2f}")
                self._exit_trade(reason="CATASTROPHE_STOP", exit_price=current_price)
                return

            # Primary Stop: 5-minute bar closed back above stop level
            if close5m > self.stop_price:
                self.log(f"STOP EXIT: 5-min close {close5m:.2f} over level {self.stop_price:.2f}")
                self._exit_trade(reason="5M_CLOSE_STOP", exit_price=current_price)
                return

            # Target 1 check: Prior LOD reached
            if not self.t1_hit and current_price <= self.target_hod_lod:
                self.t1_hit = True
                self.stop_price = self.entry_price
                self.log(f"T1 TARGET HIT at {current_price:.2f}! Stop moved to Breakeven {self.stop_price:.2f}")

            # Runner trail
            if self.t1_hit:
                trail_level = min(self.data1m.high[-1], self.ema9[0] + 0.05)
                if trail_level < self.stop_price:
                    self.stop_price = trail_level

    def _exit_trade(self, reason: str, exit_price: float):
        """Closes position and logs comprehensive trade metrics."""
        exit_time = self.data1m.datetime.datetime(0)
        self.close()

        if self.direction == TradeDirection.LONG:
            pts = exit_price - self.entry_price
        else:
            pts = self.entry_price - exit_price

        is_winner = pts > 0.0
        hold_time_minutes = (exit_time - self.entry_time).total_seconds() / 60.0

        opt_res = self.options_model.calculate_option_pnl(
            underlying_pnl_points=pts,
            hold_time_minutes=hold_time_minutes,
            is_winner=is_winner,
            contracts=self.p.contracts
        )

        setup_label = "A_PLUS_CONFLUENCE" if self.is_confluence_a_plus else self.setup_type.value
        record = {
            "date": exit_time.date(),
            "entry_time": self.entry_time,
            "exit_time": exit_time,
            "direction": self.direction.value,
            "setup_type": setup_label,
            "entry_price": self.entry_price,
            "exit_price": exit_price,
            "underlying_points": pts,
            "hold_minutes": round(hold_time_minutes, 1),
            "is_winner": is_winner,
            "exit_reason": reason,
            "option_gross_pnl": opt_res["gross_pnl"],
            "option_net_pnl": opt_res["net_pnl"],
            "total_friction": opt_res["total_friction"],
            "r_multiple": opt_res["r_multiple"]
        }
        self.trade_records.append(record)

        if not is_winner:
            self.last_loss_time = exit_time
            self.state = StrategyState.COOLDOWN
        else:
            self.state = StrategyState.IDLE

        self.log(f"TRADE CLOSED [{reason}]: Pts={pts:.2f} | Net 0DTE=${opt_res['net_pnl']:.2f} | R={opt_res['r_multiple']:.2f}R")
