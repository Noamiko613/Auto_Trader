# region imports
from AlgorithmImports import *
# endregion

class PremarketRetestOptionsAlgorithm(QCAlgorithm):
    """
    Premarket Retest Strategy for QuantConnect.
    Directly plugs into QuantConnect Cloud or LEAN CLI with real intraday equity
    and minute-resolution US Options chains (AlgoSeek).

    Rules Implemented:
    - Extended Hours: Tracks Premarket High (PMH) & Low (PML) from 04:00 to 09:30 ET.
    - 09:30 Gates: Premarket range >= $0.50, Gap <= 1.0%.
    - Confirmation: 5-minute consolidated close through level.
    - Setup Tiers: A+ Confluence (PM level + VWAP), Type A (PM Level), Type B (VWAP).
    - Contract Selection: 0DTE/1DTE Deep ITM (Delta ~0.75-0.80) or ATM per user setting.
    - Position Sizing: 2 contracts (1 contract banked at T1, 1 contract runner).
    - Exits: Synthetic underlying 5-min close stop, 50% trim at prior HOD/LOD, 15:30 ET forced flat.
    """

    def initialize(self):
        # 1. Backtest Range & Capital
        self.set_start_date(2023, 7, 1)    # 0DTE daily expirations available on SPY since mid-2023
        self.set_cash(25000)

        # 2. Parameters
        self.ticker = "SPY"
        self.contract_type = "ITM"         # 'ITM' (Delta ~0.75-0.80) or 'ATM' (Delta ~0.50)
        self.min_pm_range = 0.50          # Range gate
        self.max_gap_pct = 0.01           # 1.0% gap gate
        self.buffer_val = 0.05            # Confirmation buffer
        self.tolerance_val = 0.05         # Retest wick touch tolerance
        self.max_penetration = 0.12       # Max allowed wick penetration
        self.contracts_qty = 2            # 2 contracts: 1 trim + 1 runner
        self.enable_type_b = True         # Allow VWAP retests

        # 3. Add Equity with Extended Market Hours for Premarket (04:00 - 09:30 ET)
        equity = self.add_equity(self.ticker, Resolution.MINUTE, extended_market_hours=True)
        self.equity_symbol = equity.symbol

        # 4. Add Option Chain Subscription
        option = self.add_option(self.ticker, Resolution.MINUTE)
        self.option_symbol = option.symbol
        # Filter for 0DTE and 1DTE, strikes within 5 strikes of ATM
        option.set_filter(lambda u: u.include_weeklys().expiration(0, 1).strikes(-5, 5))

        # 5. Indicators & Consolidators
        self.vwap = self.vwap(self.equity_symbol)
        
        # 5-minute consolidator for confirmation and close-based stops
        self.consolidator_5m = TradeBarConsolidator(timedelta(minutes=5))
        self.consolidator_5m.data_consolidated += self.on_5m_bar
        self.subscription_manager.add_consolidator(self.equity_symbol, self.consolidator_5m)

        # Daily Tracking Variables
        self.current_date = None
        self.pmh = 0.0
        self.pml = float('inf')
        self.prior_close = 0.0
        self.day_open = 0.0
        self.daily_gated = False
        self.daily_trade_count = 0
        self.traded_levels_today = set()

        # Setup State
        self.state = "IDLE"              # IDLE, ARMED_A, ARMED_B, IN_POSITION
        self.direction = None            # "LONG" or "SHORT"
        self.retest_level = 0.0
        self.armed_time = None
        self.armed_bars = 0
        self.is_a_plus = False
        self.max_extension = 0.0
        self.min_extension = 0.0

        # Active Position
        self.active_contract = None
        self.entry_price = 0.0
        self.target_hod_lod = 0.0
        self.stop_price = 0.0
        self.t1_hit = False
        self.contracts_open = 0

        # Schedule End of Day Forced Liquidation at 15:30 ET
        self.schedule.on(
            self.date_rules.every_day(self.equity_symbol),
            self.time_rules.at(15, 30),
            self.flatten_positions
        )

    def on_data(self, slice: Slice):
        # 1. Update Premarket Levels (04:00 - 09:29 ET)
        if slice.bars.contains_key(self.equity_symbol):
            bar = slice.bars[self.equity_symbol]
            current_time = self.time.time()
            current_date = self.time.date()

            # New day reset
            if self.current_date != current_date:
                self.current_date = current_date
                self.pmh = 0.0
                self.pml = float('inf')
                self.daily_gated = False
                self.daily_trade_count = 0
                self.traded_levels_today.clear()
                self.state = "IDLE"

            # Premarket accumulation
            if time(4, 0) <= current_time < time(9, 30):
                self.pmh = max(self.pmh, bar.high)
                self.pml = min(self.pml, bar.low)
                return

            # Check Premarket Gates at 09:30
            if current_time >= time(9, 30) and not self.daily_gated:
                if self.day_open == 0.0:
                    self.day_open = bar.open
                    self._check_gates()

            if self.daily_gated:
                return

            # 2. Check 1-minute Wick Retest if Armed
            if self.state in ("ARMED_A", "ARMED_B") and time(9, 35) <= current_time <= time(11, 0):
                self._check_retest_and_enter(bar, slice)

            # 3. Position Management (emergency gap stops & T1 trims)
            if self.state == "IN_POSITION" and self.active_contract is not None:
                self._manage_underlying_price_action(bar)

    def _check_gates(self):
        pm_range = self.pmh - self.pml
        if pm_range < self.min_pm_range:
            self.daily_gated = True
            self.log(f"GATE: PM Range too small (${pm_range:.2f} < ${self.min_pm_range:.2f})")
            return

        if self.prior_close > 0:
            gap = abs(self.day_open - self.prior_close) / self.prior_close
            if gap > self.max_gap_pct:
                self.daily_gated = True
                self.log(f"GATE: Gap too large ({gap*100:.2f}% > {self.max_gap_pct*100:.1f}%)")
                return

    def on_5m_bar(self, sender, bar: TradeBar):
        """Called every 5 minutes from the consolidated feed."""
        current_time = self.time.time()
        close_price = bar.close

        # Update prior close at market close (16:00 ET)
        if current_time >= time(16, 0):
            self.prior_close = close_price

        if self.daily_gated:
            return

        # 1. 5-Minute Close Stop Loss Check for open positions
        if self.state == "IN_POSITION":
            if self.direction == "LONG" and close_price < self.stop_price:
                self.log(f"STOP HIT: 5-min close {close_price:.2f} under stop level {self.stop_price:.2f}")
                self.liquidate_position("5M_CLOSE_STOP")
                return
            elif self.direction == "SHORT" and close_price > self.stop_price:
                self.log(f"STOP HIT: 5-min close {close_price:.2f} over stop level {self.stop_price:.2f}")
                self.liquidate_position("5M_CLOSE_STOP")
                return

        # 2. Breakout Confirmation (09:35 - 11:00 ET)
        if self.state == "IDLE" and self.daily_trade_count < 2 and time(9, 35) <= current_time <= time(11, 0):
            vwap_val = self.vwap.current.value

            # Long Breakout
            if close_price > self.pmh + self.buffer_val and close_price > vwap_val:
                level_key = ("LONG", round(self.pmh, 1))
                if level_key in self.traded_levels_today:
                    return

                self.direction = "LONG"
                self.max_extension = close_price
                self.armed_time = self.time
                self.armed_bars = 0

                vwap_diff = abs(vwap_val - self.pmh)
                if vwap_diff <= 0.20:
                    self.is_a_plus = True
                    self.retest_level = self.pmh
                    self.state = "ARMED_A"
                    self.log(f"ARMED A+ CONFLUENCE (CALLS): PMH={self.pmh:.2f}, VWAP={vwap_val:.2f}")
                elif vwap_val > self.pmh and self.enable_type_b:
                    self.is_a_plus = False
                    self.retest_level = vwap_val
                    self.state = "ARMED_B"
                    self.log(f"ARMED TYPE B (CALLS): VWAP Retest at {vwap_val:.2f}")
                else:
                    self.is_a_plus = False
                    self.retest_level = self.pmh
                    self.state = "ARMED_A"
                    self.log(f"ARMED TYPE A (CALLS): PMH Retest at {self.pmh:.2f}")

            # Short Breakout
            elif close_price < self.pml - self.buffer_val and close_price < vwap_val:
                level_key = ("SHORT", round(self.pml, 1))
                if level_key in self.traded_levels_today:
                    return

                self.direction = "SHORT"
                self.min_extension = close_price
                self.armed_time = self.time
                self.armed_bars = 0

                vwap_diff = abs(vwap_val - self.pml)
                if vwap_diff <= 0.20:
                    self.is_a_plus = True
                    self.retest_level = self.pml
                    self.state = "ARMED_A"
                    self.log(f"ARMED A+ CONFLUENCE (PUTS): PML={self.pml:.2f}, VWAP={vwap_val:.2f}")
                elif vwap_val < self.pml and self.enable_type_b:
                    self.is_a_plus = False
                    self.retest_level = vwap_val
                    self.state = "ARMED_B"
                    self.log(f"ARMED TYPE B (PUTS): VWAP Retest at {vwap_val:.2f}")
                else:
                    self.is_a_plus = False
                    self.retest_level = self.pml
                    self.state = "ARMED_A"
                    self.log(f"ARMED TYPE A (PUTS): PML Retest at {self.pml:.2f}")

    def _check_retest_and_enter(self, bar: TradeBar, slice: Slice):
        self.armed_bars += 1
        level = self.vwap.current.value if self.state == "ARMED_B" else self.retest_level

        if self.direction == "LONG":
            self.max_extension = max(self.max_extension, bar.high)

            # Expiry: Overextension > $1.50 or > 15 minutes
            if (self.max_extension - level) > 1.50 or self.armed_bars > 15:
                self.state = "IDLE"
                return

            # Wick Retest Touch
            penetration = level - bar.low
            if (level - bar.low) <= self.tolerance_val and penetration <= self.max_penetration and bar.close >= level:
                self._execute_options_order(slice, OptionRight.CALL)

        elif self.direction == "SHORT":
            self.min_extension = min(self.min_extension, bar.low)

            if (level - self.min_extension) > 1.50 or self.armed_bars > 15:
                self.state = "IDLE"
                return

            penetration = bar.high - level
            if (bar.high - level) <= self.tolerance_val and penetration <= self.max_penetration and bar.close <= level:
                self._execute_options_order(slice, OptionRight.PUT)

    def _execute_options_order(self, slice: Slice, right: OptionRight):
        """Finds the optimal option contract from the real AlgoSeek options chain."""
        if not slice.option_chains.contains_key(self.option_symbol):
            return

        chain = slice.option_chains[self.option_symbol]
        contracts = [c for c in chain if c.right == right]
        if not contracts:
            return

        # Sort by nearest expiry (0DTE/1DTE)
        contracts = sorted(contracts, key=lambda c: c.expiry)
        nearest_expiry = contracts[0].expiry
        same_expiry_contracts = [c for c in contracts if c.expiry == nearest_expiry]

        # Select Strike based on contract_type
        underlying_price = self.securities[self.equity_symbol].price
        if self.contract_type == "ITM":
            # Deep ITM: Calls with Strike < underlying (Delta ~0.75-0.80), Puts with Strike > underlying
            if right == OptionRight.CALL:
                itm_contracts = [c for c in same_expiry_contracts if c.strike < underlying_price]
                selected = max(itm_contracts, key=lambda c: c.strike) if itm_contracts else same_expiry_contracts[0]
            else:
                itm_contracts = [c for c in same_expiry_contracts if c.strike > underlying_price]
                selected = min(itm_contracts, key=lambda c: c.strike) if itm_contracts else same_expiry_contracts[0]
        else:
            # ATM: closest strike to underlying price
            selected = min(same_expiry_contracts, key=lambda c: abs(c.strike - underlying_price))

        if selected is None:
            return

        # Execute Market Buy Order for 2 contracts
        self.market_order(selected.symbol, self.contracts_qty)
        self.active_contract = selected.symbol
        self.entry_price = underlying_price
        self.stop_price = self.retest_level
        self.target_hod_lod = self.max_extension if self.direction == "LONG" else self.min_extension
        self.t1_hit = False
        self.contracts_open = self.contracts_qty
        self.state = "IN_POSITION"
        self.daily_trade_count += 1
        self.traded_levels_today.add((self.direction, round(self.retest_level, 1)))

        self.log(f"BOUGHT {self.contracts_qty}x {selected.symbol} | Underlying: {underlying_price:.2f} | Level: {self.stop_price:.2f} | Target: {self.target_hod_lod:.2f}")

    def _manage_underlying_price_action(self, bar: TradeBar):
        current_price = bar.close

        if self.direction == "LONG":
            # Take Profit 1 (50% trim at prior HOD)
            if not self.t1_hit and current_price >= self.target_hod_lod:
                self.t1_hit = True
                trim_qty = self.contracts_open // 2
                if trim_qty > 0:
                    self.market_order(self.active_contract, -trim_qty)
                    self.contracts_open -= trim_qty
                    self.stop_price = self.entry_price  # Move stop to Breakeven
                    self.log(f"TRIMMED 50% ({trim_qty}x) at HOD {current_price:.2f}! Stop moved to Breakeven {self.stop_price:.2f}")

        elif self.direction == "SHORT":
            if not self.t1_hit and current_price <= self.target_hod_lod:
                self.t1_hit = True
                trim_qty = self.contracts_open // 2
                if trim_qty > 0:
                    self.market_order(self.active_contract, -trim_qty)
                    self.contracts_open -= trim_qty
                    self.stop_price = self.entry_price
                    self.log(f"TRIMMED 50% ({trim_qty}x) at LOD {current_price:.2f}! Stop moved to Breakeven {self.stop_price:.2f}")

    def liquidate_position(self, reason: str):
        if self.active_contract is not None:
            self.liquidate(self.active_contract)
            self.log(f"POSITION LIQUIDATED [{reason}]")
            self.active_contract = None
            self.contracts_open = 0
            self.state = "IDLE"

    def flatten_positions(self):
        """Forced liquidation at 15:30 ET to avoid holding 0DTE into the close."""
        if self.active_contract is not None:
            self.log("EOD FLATTEN AT 15:30 ET")
            self.liquidate_position("EOD_FLATTEN")
        self.state = "IDLE"
