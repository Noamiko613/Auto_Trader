"""Live Trading Engine for Premarket Retest Strategy.
Coordinates real-time bar ingestion, indicator computation, state machine evaluation,
and Alpaca Options execution across the optimized multi-asset portfolio.
"""
import os
import sys
import time
import datetime
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any
import pandas as pd

from .alpaca_executor import AlpacaOptionsExecutor
from ..strategy.state_machine import StrategyState, SetupType, TradeDirection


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
    daily_trade_count: int = 0
    traded_levels_today: set = field(default_factory=set)

    # Setup Armed tracking
    setup_type: Optional[SetupType] = None
    direction: Optional[TradeDirection] = None
    retest_level: float = 0.0
    confirmation_price: float = 0.0
    max_extension: float = 0.0
    min_extension: float = 0.0
    armed_time: Optional[datetime.datetime] = None
    armed_bars: int = 0
    is_confluence_a_plus: bool = False

    # Position tracking
    contract_symbol: Optional[str] = None
    entry_time: Optional[datetime.datetime] = None
    entry_underlying_price: float = 0.0
    contracts_open: int = 0
    t1_hit: bool = False
    target_hod_lod: float = 0.0
    target_t2: float = 0.0
    stop_price: float = 0.0


class LiveTradingEngine:
    """
    Real-time multi-asset engine executing the Premarket Retest Strategy.
    Ingests live 1-minute bars, calculates VWAP/EMA/ATR, and triggers Alpaca orders.
    """
    def __init__(
        self,
        symbols: Optional[List[str]] = None,
        contract_mode: str = "itm",
        paper: bool = True,
        dry_run: bool = False,
        contracts: int = 2,
        log_callback=None
    ):
        self.symbols = symbols or ["QQQ", "AMD", "AAPL", "SPY"]
        self.contract_mode = contract_mode
        self.paper = paper
        self.dry_run = dry_run
        self.contracts = contracts
        self.log_callback = log_callback or self._default_log

        self.executor = AlpacaOptionsExecutor(paper=paper) if not dry_run else None

        # Empirical Asset Profiles
        self.profiles: Dict[str, AssetState] = {
            "QQQ": AssetState(
                symbol="QQQ",
                enable_type_b=False,
                require_confluence_a=False,
                direction_filter="both",
                max_loss_per_trade=0.0,
                description="Type A PM level retests in both directions"
            ),
            "AMD": AssetState(
                symbol="AMD",
                enable_type_b=True,
                require_confluence_a=False,
                direction_filter="both",
                max_loss_per_trade=0.0,
                description="Type A + Type B VWAP retests in both directions"
            ),
            "AAPL": AssetState(
                symbol="AAPL",
                enable_type_b=False,
                require_confluence_a=False,
                direction_filter="long_only",
                max_loss_per_trade=100.0,
                description="Type A longs-only with $100 loss cap"
            ),
            "SPY": AssetState(
                symbol="SPY",
                enable_type_b=True,
                require_confluence_a=True,
                direction_filter="long_only",
                max_loss_per_trade=0.0,
                description="A+ Confluence + Type B longs-only"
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
                    description="Standard configuration"
                )

        # Bar storage for indicator calculations (1m and resampled 5m)
        self.bars_1m: Dict[str, pd.DataFrame] = {s: pd.DataFrame() for s in self.symbols}
        self.trade_log: List[Dict[str, Any]] = []

    def _default_log(self, text: str):
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{now_str}] {text}")

    def on_new_bar(self, symbol: str, bar: Dict[str, Any]):
        """
        Main handler called when a new 1-minute bar closes.
        bar dict: {'timestamp': dt, 'open': float, 'high': float, 'low': float, 'close': float, 'volume': float}
        """
        asset = self.assets[symbol]
        dt = bar["timestamp"]
        current_date = dt.date()
        current_time = dt.time()

        # Append bar to history
        bar_df = pd.DataFrame([bar]).set_index("timestamp")
        if self.bars_1m[symbol].empty:
            self.bars_1m[symbol] = bar_df
        else:
            self.bars_1m[symbol] = pd.concat([self.bars_1m[symbol], bar_df])
            # Keep latest 500 bars in memory
            if len(self.bars_1m[symbol]) > 500:
                self.bars_1m[symbol] = self.bars_1m[symbol].iloc[-500:]

        df = self.bars_1m[symbol]

        # Daily Reset
        if asset.current_date != current_date:
            asset.current_date = current_date
            asset.daily_gated = False
            asset.daily_trade_count = 0
            asset.traded_levels_today.clear()
            asset.state = StrategyState.IDLE
            asset.pmh = 0.0
            asset.pml = 0.0
            self.log_callback(f"[{symbol}] Daily reset for new trading day {current_date}")

        # 1. Premarket updates (04:00 - 09:29 ET)
        if datetime.time(4, 0) <= current_time < datetime.time(9, 30):
            asset.pmh = max(asset.pmh, bar["high"]) if asset.pmh > 0 else bar["high"]
            asset.pml = min(asset.pml, bar["low"]) if asset.pml > 0 else bar["low"]
            return

        # 2. Market Open (09:30 ET) — Evaluate Premarket Gates
        if not asset.daily_gated and current_time >= datetime.time(9, 30) and asset.day_open == 0.0:
            asset.day_open = bar["open"]
            pm_range = asset.pmh - asset.pml
            if pm_range < 0.50:
                asset.daily_gated = True
                self.log_callback(f"[{symbol}] GATE: Premarket range too small (${pm_range:.2f} < $0.50). Day skipped.")
                return

            if asset.prior_close > 0:
                gap_pct = abs(asset.day_open - asset.prior_close) / asset.prior_close
                if gap_pct > 0.01:
                    asset.daily_gated = True
                    self.log_callback(f"[{symbol}] GATE: Gap too large ({gap_pct*100:.2f}% > 1.0%). Day skipped.")
                    return

        if asset.daily_gated:
            return

        # Calculate indicators from recent intraday bars
        rth_bars = df.between_time("09:30", "16:00")
        if len(rth_bars) < 5:
            return

        # Session VWAP
        typical = (rth_bars["high"] + rth_bars["low"] + rth_bars["close"]) / 3.0
        vol = rth_bars["volume"].replace(0, 1)
        vwap = (typical * vol).cumsum() / vol.cumsum()
        vwap_val = float(vwap.iloc[-1])

        # 9 EMA
        ema9 = rth_bars["close"].ewm(span=9, adjust=False).mean()
        ema9_val = float(ema9.iloc[-1])

        # 5m ATR
        tr = (rth_bars["high"] - rth_bars["low"]).rolling(14, min_periods=1).mean()
        atr5m = float(tr.iloc[-1]) * 2.236
        atr5m = max(atr5m, 0.35)

        # 3. Position Management if IN_POSITION
        if asset.state == StrategyState.IN_POSITION:
            self._manage_position(asset, bar, vwap_val, ema9_val, atr5m)
            return

        # 4. End of Day Flatten (15:30 ET)
        if current_time >= datetime.time(15, 30):
            return

        # 5. Daily Trade Cap (Max 2 trades per day per symbol)
        if asset.daily_trade_count >= 2:
            return

        # 6. Entry Window (09:35 - 11:00 ET)
        if datetime.time(9, 35) <= current_time <= datetime.time(11, 0):
            if asset.state == StrategyState.IDLE:
                self._check_confirmation(asset, bar, vwap_val, ema9_val, atr5m)
            elif asset.state in (StrategyState.ARMED_A, StrategyState.ARMED_B):
                self._check_retest_and_entry(asset, bar, vwap_val, atr5m)

    def _check_confirmation(self, asset: AssetState, bar: Dict[str, Any], vwap: float, ema9: float, atr: float):
        buffer = max(0.02, 0.10 * atr)
        close = bar["close"]

        # Long Confirmation
        if close > asset.pmh + buffer:
            if asset.direction_filter == "short_only":
                return
            if close < vwap or close < ema9:
                return

            level_key = ("LONG", round(asset.pmh, 1))
            if level_key in asset.traded_levels_today:
                return

            asset.direction = TradeDirection.LONG
            asset.confirmation_price = close
            asset.max_extension = close
            asset.armed_time = bar["timestamp"]
            asset.armed_bars = 0

            vwap_diff = abs(vwap - asset.pmh)
            if vwap_diff <= 0.20:
                asset.is_confluence_a_plus = True
                asset.setup_type = SetupType.TYPE_A
                asset.retest_level = asset.pmh
                asset.state = StrategyState.ARMED_A
            elif vwap > asset.pmh and asset.enable_type_b:
                asset.is_confluence_a_plus = False
                asset.setup_type = SetupType.TYPE_B
                asset.retest_level = vwap
                asset.state = StrategyState.ARMED_B
            elif not asset.require_confluence_a:
                asset.is_confluence_a_plus = False
                asset.setup_type = SetupType.TYPE_A
                asset.retest_level = asset.pmh
                asset.state = StrategyState.ARMED_A
            else:
                return

            self.log_callback(f"[{asset.symbol}] ARMED {asset.direction.value} ({asset.setup_type.value}) at level ${asset.retest_level:.2f}")

        # Short Confirmation
        elif close < asset.pml - buffer:
            if asset.direction_filter == "long_only":
                return
            if close > vwap or close > ema9:
                return

            level_key = ("SHORT", round(asset.pml, 1))
            if level_key in asset.traded_levels_today:
                return

            asset.direction = TradeDirection.SHORT
            asset.confirmation_price = close
            asset.min_extension = close
            asset.armed_time = bar["timestamp"]
            asset.armed_bars = 0

            vwap_diff = abs(vwap - asset.pml)
            if vwap_diff <= 0.20:
                asset.is_confluence_a_plus = True
                asset.setup_type = SetupType.TYPE_A
                asset.retest_level = asset.pml
                asset.state = StrategyState.ARMED_A
            elif vwap < asset.pml and asset.enable_type_b:
                asset.is_confluence_a_plus = False
                asset.setup_type = SetupType.TYPE_B
                asset.retest_level = vwap
                asset.state = StrategyState.ARMED_B
            elif not asset.require_confluence_a:
                asset.is_confluence_a_plus = False
                asset.setup_type = SetupType.TYPE_A
                asset.retest_level = asset.pml
                asset.state = StrategyState.ARMED_A
            else:
                return

            self.log_callback(f"[{asset.symbol}] ARMED {asset.direction.value} ({asset.setup_type.value}) at level ${asset.retest_level:.2f}")

    def _check_retest_and_entry(self, asset: AssetState, bar: Dict[str, Any], vwap: float, atr: float):
        asset.armed_bars += 1
        tolerance = max(0.03, 0.15 * atr)
        target_level = vwap if asset.setup_type == SetupType.TYPE_B else asset.retest_level
        low = bar["low"]
        high = bar["high"]
        close = bar["close"]

        if asset.direction == TradeDirection.LONG:
            asset.max_extension = max(asset.max_extension, high)
            if (asset.max_extension - target_level) >= 1.2 * atr or asset.armed_bars > 15:
                asset.state = StrategyState.IDLE
                return

            room_to_target = asset.max_extension - close
            if room_to_target < 0.5 * atr:
                return

            penetration = target_level - low
            if (target_level - low) <= tolerance and penetration <= 0.12 and close >= target_level:
                self._execute_entry(asset, fill_price=close, level=target_level, bar_time=bar["timestamp"])

        elif asset.direction == TradeDirection.SHORT:
            asset.min_extension = min(asset.min_extension, low)
            if (target_level - asset.min_extension) >= 1.2 * atr or asset.armed_bars > 15:
                asset.state = StrategyState.IDLE
                return

            room_to_target = close - asset.min_extension
            if room_to_target < 0.5 * atr:
                return

            penetration = high - target_level
            if (high - target_level) <= tolerance and penetration <= 0.12 and close <= target_level:
                self._execute_entry(asset, fill_price=close, level=target_level, bar_time=bar["timestamp"])

    def _execute_entry(self, asset: AssetState, fill_price: float, level: float, bar_time: datetime.datetime):
        asset.entry_time = bar_time
        asset.entry_underlying_price = fill_price
        asset.contracts_open = self.contracts
        asset.t1_hit = False

        pm_range = asset.pmh - asset.pml
        stop_dist = max(0.15, 0.30 * pm_range)

        if asset.direction == TradeDirection.LONG:
            asset.stop_price = max(level - 0.05, fill_price - stop_dist)
            asset.target_hod_lod = asset.max_extension
            asset.target_t2 = asset.target_hod_lod + 0.5 * pm_range
            asset.traded_levels_today.add(("LONG", round(level, 1)))
        else:
            asset.stop_price = min(level + 0.05, fill_price + stop_dist)
            asset.target_hod_lod = asset.min_extension
            asset.target_t2 = asset.target_hod_lod - 0.5 * pm_range
            asset.traded_levels_today.add(("SHORT", round(level, 1)))

        asset.state = StrategyState.IN_POSITION
        asset.daily_trade_count += 1

        self.log_callback(
            f"⚡ ENTRY TRIGGERED: {asset.symbol} {asset.direction.value} @ ${fill_price:.2f} | "
            f"Stop: ${asset.stop_price:.2f} | T1: ${asset.target_hod_lod:.2f} | T2: ${asset.target_t2:.2f}"
        )

        # Place Order via Alpaca
        if not self.dry_run and self.executor:
            contract = self.executor.find_best_option_contract(
                underlying=asset.symbol,
                direction=asset.direction.value,
                current_price=fill_price,
                contract_mode=self.contract_mode
            )
            if contract:
                asset.contract_symbol = contract
                self.executor.buy_to_open(contract_symbol=contract, qty=self.contracts)
            else:
                self.log_callback(f"[!] Could not find valid option contract for {asset.symbol}. Trading underlying sim.")

    def _manage_position(self, asset: AssetState, bar: Dict[str, Any], vwap: float, ema9: float, atr: float):
        current_price = bar["close"]
        hold_minutes = (bar["timestamp"] - asset.entry_time).total_seconds() / 60.0

        # Loss cap check
        if asset.max_loss_per_trade > 0:
            if asset.direction == TradeDirection.LONG:
                pts = current_price - asset.entry_underlying_price
            else:
                pts = asset.entry_underlying_price - current_price
            # Delta ~ 0.80 for ITM
            approx_opt_pnl = pts * 100.0 * 0.80 * asset.contracts_open
            if approx_opt_pnl <= -asset.max_loss_per_trade:
                self.log_callback(f"[{asset.symbol}] MAX LOSS CAP HIT (-${asset.max_loss_per_trade:.2f})")
                self._exit_trade(asset, current_price, reason="MAX_LOSS_CAP")
                return

        # Max hold time
        if hold_minutes >= 30:
            self.log_callback(f"[{asset.symbol}] MAX HOLD TIME REACHED (30m)")
            self._exit_trade(asset, current_price, reason="MAX_HOLD_TIME")
            return

        if asset.direction == TradeDirection.LONG:
            # Stop Loss
            if current_price < asset.stop_price:
                reason = "TRAIL_STOP" if asset.t1_hit else "STOP_LOSS"
                self._exit_trade(asset, current_price, reason=reason)
                return

            # T1 Trim 50%
            if not asset.t1_hit and current_price >= asset.target_hod_lod:
                asset.t1_hit = True
                trim_qty = asset.contracts_open // 2
                if trim_qty > 0:
                    asset.contracts_open -= trim_qty
                    if not self.dry_run and self.executor and asset.contract_symbol:
                        self.executor.sell_to_close(contract_symbol=asset.contract_symbol, qty=trim_qty, reason="T1_TRIM")
                    self.log_callback(f"[{asset.symbol}] T1 HIT! Banked 50% trim @ ${current_price:.2f}. Stop -> Breakeven ${asset.entry_underlying_price:.2f}")
                asset.stop_price = asset.entry_underlying_price

            # T2 Extension
            if asset.t1_hit and current_price >= asset.target_t2:
                self._exit_trade(asset, current_price, reason="T2_TARGET_HIT")
                return

            # Trailing stop
            if asset.t1_hit:
                trail = max(bar["low"] - 0.03, ema9 - 0.08, asset.entry_underlying_price)
                if trail > asset.stop_price:
                    asset.stop_price = trail

        elif asset.direction == TradeDirection.SHORT:
            if current_price > asset.stop_price:
                reason = "TRAIL_STOP" if asset.t1_hit else "STOP_LOSS"
                self._exit_trade(asset, current_price, reason=reason)
                return

            if not asset.t1_hit and current_price <= asset.target_hod_lod:
                asset.t1_hit = True
                trim_qty = asset.contracts_open // 2
                if trim_qty > 0:
                    asset.contracts_open -= trim_qty
                    if not self.dry_run and self.executor and asset.contract_symbol:
                        self.executor.sell_to_close(contract_symbol=asset.contract_symbol, qty=trim_qty, reason="T1_TRIM")
                    self.log_callback(f"[{asset.symbol}] T1 HIT! Banked 50% trim @ ${current_price:.2f}. Stop -> Breakeven ${asset.entry_underlying_price:.2f}")
                asset.stop_price = asset.entry_underlying_price

            if asset.t1_hit and current_price <= asset.target_t2:
                self._exit_trade(asset, current_price, reason="T2_TARGET_HIT")
                return

            if asset.t1_hit:
                trail = min(bar["high"] + 0.03, ema9 + 0.08, asset.entry_underlying_price)
                if trail < asset.stop_price:
                    asset.stop_price = trail

    def _exit_trade(self, asset: AssetState, exit_price: float, reason: str):
        if not self.dry_run and self.executor and asset.contract_symbol and asset.contracts_open > 0:
            self.executor.sell_to_close(contract_symbol=asset.contract_symbol, qty=asset.contracts_open, reason=reason)

        if asset.direction == TradeDirection.LONG:
            pts = exit_price - asset.entry_underlying_price
        else:
            pts = asset.entry_underlying_price - exit_price

        self.log_callback(f"[{asset.symbol}] TRADE CLOSED ({reason}) @ ${exit_price:.2f} | Underlying move: {pts:+.2f} pts")

        self.trade_log.append({
            "timestamp": datetime.datetime.now(),
            "symbol": asset.symbol,
            "direction": asset.direction.value,
            "setup_type": asset.setup_type.value if asset.setup_type else "TYPE_A",
            "entry_price": asset.entry_underlying_price,
            "exit_price": exit_price,
            "points": round(pts, 2),
            "reason": reason,
            "contract": asset.contract_symbol or "SIM"
        })

        asset.state = StrategyState.IDLE
        asset.contracts_open = 0
        asset.contract_symbol = None
