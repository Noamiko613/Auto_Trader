"""Dedicated Trade Logger for Auto_Trader.
Records every trading decision (entry, trim, trailing stop, exit) with comprehensive details,
organized cleanly per-trade in human-readable and structured machine formats:
  - logs/trade_log.txt  : Clean, organized per-trade readable journal with complete decision timeline and P&L
  - logs/trades.json    : Full structured JSON persistence for programmatic access and dashboards
  - logs/trades.csv     : Tabular CSV summary for spreadsheets and quantitative analysis
"""
import os
import sys
import json
import csv
import datetime
from zoneinfo import ZoneInfo
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, field, asdict, fields

ET_TZ = ZoneInfo("America/New_York")


def market_today() -> datetime.date:
    """Today's date in the market timezone, not the operator's local zone."""
    return datetime.datetime.now(ET_TZ).date()


def format_dollar_pnl(val: float) -> str:
    """Formats dollar PnL as +$X.XX or -$X.XX cleanly."""
    return f"+${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"


@dataclass
class TradeEvent:
    timestamp: str
    event_type: str  # ENTRY, TRIM, TRAIL_STOP, T2_TRAIL_STOP, EXIT, NOTE
    description: str
    underlying_price: float
    option_price: float
    qty: int
    pnl: float = 0.0
    details: Dict[str, Any] = field(default_factory=dict)



@dataclass
class TradeRecord:
    trade_id: str
    trade_number: int
    date: str  # YYYY-MM-DD
    symbol: str
    direction: str  # LONG / SHORT
    contract_symbol: str
    contract_type: str  # CALL / PUT
    setup_type: str  # TYPE_A, TYPE_B, A_PLUS_CONFLUENCE

    # Entry Details
    entry_time: str
    entry_underlying_price: float
    entry_option_price: float
    initial_contracts: int
    entry_reason: str
    retest_level: float
    stop_price: float
    target_t1: float
    target_t2: float
    capital_invested: float
    initial_stop_price: float = 0.0  # Original thesis stop before any trailing
    initial_risk_points: float = 0.0  # Real risk unit (ATR/1R), not the thesis stop
    hard_stop_price: float = 0.0      # Capital-protection stop at entry -/+ 1R
    planned_risk_dollars: float = 0.0  # Dollar risk used for R-multiples
    retest_low: float = 0.0
    retest_high: float = 0.0

    # Trim Details
    trimmed: bool = False
    trim_time: Optional[str] = None
    trim_underlying_price: Optional[float] = None
    trim_option_price: Optional[float] = None
    trim_qty: int = 0
    trim_reason: Optional[str] = None
    banked_trim_pnl: float = 0.0

    # Exit Details
    exit_time: Optional[str] = None
    exit_underlying_price: Optional[float] = None
    exit_option_price: Optional[float] = None
    exit_reason: Optional[str] = None
    detailed_exit_reason: Optional[str] = None
    remaining_qty_exited: int = 0
    final_exit_qty: int = 0
    runner_pnl: float = 0.0

    # Performance / Outcomes
    status: str = "OPEN"  # OPEN or CLOSED
    is_winner: bool = False
    result: str = "OPEN"  # WIN, LOSS, BREAKEVEN, OPEN
    setup_failed: bool = False  # Stopped out / invalidated, even if net PnL > 0
    underlying_points: float = 0.0
    total_net_pnl: float = 0.0
    return_pct: float = 0.0
    hold_duration_minutes: float = 0.0
    r_multiple: float = 0.0
    mfe_points: float = 0.0
    mae_points: float = 0.0
    mfe_option_price: float = 0.0
    mae_option_price: float = 0.0

    # Decision Timeline
    events: List[Dict[str, Any]] = field(default_factory=list)


class TradeLogger:
    """
    Manages live trade logging, ensuring every decision to buy, trim, trail,
    and sell is recorded with all reasons, prices, dates, times, and PnL.
    """
    def __init__(self, log_dir: str = "logs"):
        self.log_dir = log_dir
        os.makedirs(self.log_dir, exist_ok=True)

        self.text_log_path = os.path.join(self.log_dir, "trade_log.txt")
        self.json_log_path = os.path.join(self.log_dir, "trades.json")
        self.csv_log_path = os.path.join(self.log_dir, "trades.csv")

        self.trades: Dict[str, TradeRecord] = {}
        self._load_from_json()

    def _load_from_json(self):
        """Loads existing trades from JSON file to maintain persistence across runs."""
        if os.path.exists(self.json_log_path):
            try:
                with open(self.json_log_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    valid_fields = {f.name for f in fields(TradeRecord)}
                    for item in data:
                        # Be tolerant of records written by older versions
                        # (missing or extra keys) so a schema change never
                        # prevents the journal from loading.
                        filtered = {k: v for k, v in item.items() if k in valid_fields}
                        trade = TradeRecord(**filtered)
                        # Older records predate the initial-stop field; fall
                        # back to the stored stop so R-multiples stay sane.
                        if not trade.initial_stop_price:
                            trade.initial_stop_price = trade.stop_price
                        self.trades[trade.trade_id] = trade
            except Exception as e:
                print(f"[TradeLogger] Warning loading existing trades: {e}", file=sys.stderr)

    def _save_json(self):
        """Saves all trades to JSON file."""
        try:
            records = [asdict(t) for t in self.trades.values()]
            tmp_path = self.json_log_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(records, f, indent=2, default=str)
            if os.path.exists(self.json_log_path):
                os.replace(tmp_path, self.json_log_path)
            else:
                os.rename(tmp_path, self.json_log_path)
        except Exception as e:
            print(f"[TradeLogger] Error saving JSON: {e}", file=sys.stderr)

    def _save_csv(self):
        """Saves all trades to tabular CSV file."""
        fieldnames = [
            "trade_id", "trade_number", "date", "symbol", "direction", "contract_symbol",
            "setup_type", "status", "result", "setup_failed", "entry_time", "entry_underlying_price",
            "entry_option_price", "initial_contracts", "capital_invested", "retest_level",
            "retest_low", "retest_high", "stop_price", "initial_stop_price",
            "initial_risk_points", "hard_stop_price", "planned_risk_dollars",
            "target_t1", "target_t2", "entry_reason", "trimmed", "trim_time",
            "trim_underlying_price", "trim_option_price", "trim_qty", "banked_trim_pnl",
            "trim_reason", "exit_time", "exit_underlying_price", "exit_option_price",
            "exit_reason", "underlying_points", "runner_pnl", "total_net_pnl",
            "return_pct", "hold_duration_minutes", "r_multiple",
            "mfe_points", "mae_points", "mfe_option_price", "mae_option_price", "final_exit_qty"
        ]
        try:
            tmp_path = self.csv_log_path + ".tmp"
            with open(tmp_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for t in self.trades.values():
                    row = asdict(t)
                    row.pop("events", None)
                    row.pop("is_winner", None)
                    row.pop("detailed_exit_reason", None)
                    row.pop("remaining_qty_exited", None)
                    writer.writerow({k: row.get(k, "") for k in fieldnames})
            if os.path.exists(self.csv_log_path):
                os.replace(tmp_path, self.csv_log_path)
            else:
                os.rename(tmp_path, self.csv_log_path)
        except Exception as e:
            print(f"[TradeLogger] Error saving CSV: {e}", file=sys.stderr)

    def _save_text_log(self):
        """Regenerates the human-readable trade log file with organized per-trade chapters."""
        try:
            stats = self.get_stats()
            tmp_path = self.text_log_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("=" * 100 + "\n")
                f.write("                     📊 AUTO_TRADER OFFICIAL TRADE JOURNAL\n")
                f.write("               Organized Per-Trade Log of All Decisions & Outcomes\n")
                f.write("=" * 100 + "\n")
                f.write(f"Total Trades Logged:  {stats['total_trades']}\n")
                f.write(f"Winning Trades:       {stats['wins']}  ({stats['win_rate']:.1f}% Win Rate)\n")
                f.write(f"Losing Trades:        {stats['losses']}\n")
                f.write(f"Open Positions:       {stats['open']}\n")
                f.write(f"Cumulative Net P&L:   {format_dollar_pnl(stats['total_pnl'])}\n")
                f.write(f"Last Log Update:      {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write("=" * 100 + "\n\n")

                if not self.trades:
                    f.write("No trades recorded yet. Waiting for market setup confirmation...\n")
                else:
                    for trade in sorted(self.trades.values(), key=lambda x: x.trade_number):
                        f.write(self.format_trade_block(trade))
                        f.write("\n\n")

            if os.path.exists(self.text_log_path):
                os.replace(tmp_path, self.text_log_path)
            else:
                os.rename(tmp_path, self.text_log_path)
        except Exception as e:
            print(f"[TradeLogger] Error saving text log: {e}", file=sys.stderr)

    def sync_all(self):
        """Persists all formats atomically."""
        self._save_json()
        self._save_csv()
        self._save_text_log()

    def start_trade(
        self,
        symbol: str,
        direction: str,
        contract_symbol: str,
        contract_type: str,
        setup_type: str,
        entry_time: datetime.datetime,
        entry_underlying_price: float,
        entry_option_price: float,
        initial_contracts: int,
        entry_reason: str,
        retest_level: float,
        stop_price: float,
        target_t1: float,
        target_t2: float,
        initial_stop_price: Optional[float] = None,
        initial_risk_points: float = 0.0,
        hard_stop_price: float = 0.0,
        planned_risk_dollars: float = 0.0,
        retest_low: float = 0.0,
        retest_high: float = 0.0,
    ) -> str:
        """
        Logs a new trade entry decision.
        Returns the unique trade_id.
        """
        date_str = entry_time.strftime("%Y-%m-%d")
        trade_num = len(self.trades) + 1
        trade_id = f"TRD-{entry_time.strftime('%Y%m%d')}-{symbol}-{trade_num:03d}"
        capital = entry_option_price * 100.0 * initial_contracts

        entry_event = TradeEvent(
            timestamp=entry_time.strftime("%Y-%m-%d %H:%M:%S"),
            event_type="ENTRY",
            description=(
                f"BOUGHT TO OPEN {initial_contracts}x {contract_symbol} @ ${entry_option_price:.2f} "
                f"(Underlying ${entry_underlying_price:.2f}). Reason: {entry_reason}"
            ),
            underlying_price=entry_underlying_price,
            option_price=entry_option_price,
            qty=initial_contracts,
            pnl=0.0,
            details={
                "action": "BUY_TO_OPEN",
                "stop_price": stop_price,
                "target_t1": target_t1,
                "target_t2": target_t2,
                "retest_level": retest_level,
                "initial_risk_points": initial_risk_points,
                "hard_stop_price": hard_stop_price,
                "planned_risk_dollars": planned_risk_dollars,
                "retest_low": retest_low,
                "retest_high": retest_high,
            }
        )

        trade = TradeRecord(
            trade_id=trade_id,
            trade_number=trade_num,
            date=date_str,
            symbol=symbol,
            direction=direction.upper(),
            contract_symbol=contract_symbol,
            contract_type=contract_type.upper(),
            setup_type=setup_type,
            entry_time=entry_time.strftime("%Y-%m-%d %H:%M:%S"),
            entry_underlying_price=round(entry_underlying_price, 2),
            entry_option_price=round(entry_option_price, 2),
            initial_contracts=initial_contracts,
            entry_reason=entry_reason,
            retest_level=round(retest_level, 2),
            stop_price=round(stop_price, 2),
            initial_stop_price=round(initial_stop_price if initial_stop_price is not None else stop_price, 2),
            initial_risk_points=round(initial_risk_points, 2),
            hard_stop_price=round(hard_stop_price, 2),
            planned_risk_dollars=round(planned_risk_dollars, 2),
            retest_low=round(retest_low, 2),
            retest_high=round(retest_high, 2),
            target_t1=round(target_t1, 2),
            target_t2=round(target_t2, 2),
            capital_invested=round(capital, 2),
            status="OPEN",
            result="OPEN",
            events=[asdict(entry_event)]
        )

        self.trades[trade_id] = trade
        self.sync_all()
        return trade_id

    def record_trim(
        self,
        trade_id: str,
        trim_time: datetime.datetime,
        trim_underlying_price: float,
        trim_option_price: float,
        trim_qty: int,
        trim_reason: str,
        banked_trim_pnl: float
    ):
        """Logs a partial position trim decision (e.g. T1 target hit)."""
        trade = self.trades.get(trade_id)
        if not trade:
            return

        trade.trimmed = True
        trade.trim_time = trim_time.strftime("%Y-%m-%d %H:%M:%S")
        trade.trim_underlying_price = round(trim_underlying_price, 2)
        trade.trim_option_price = round(trim_option_price, 2)
        trade.trim_qty = trim_qty
        trade.trim_reason = trim_reason
        trade.banked_trim_pnl = round(banked_trim_pnl, 2)

        # Move stop to breakeven
        trade.stop_price = trade.entry_underlying_price

        trim_event = TradeEvent(
            timestamp=trim_time.strftime("%Y-%m-%d %H:%M:%S"),
            event_type="TRIM",
            description=(
                f"TRIM (T1 HIT): Sold {trim_qty}x {trade.contract_symbol} @ ${trim_option_price:.2f} "
                f"(Underlying ${trim_underlying_price:.2f}). Reason: {trim_reason}. "
                f"Banked PnL: ${banked_trim_pnl:+,.2f}. Stop raised to Breakeven (${trade.entry_underlying_price:.2f})"
            ),
            underlying_price=trim_underlying_price,
            option_price=trim_option_price,
            qty=trim_qty,
            pnl=banked_trim_pnl,
            details={"banked_trim_pnl": banked_trim_pnl, "stop_moved_to": trade.entry_underlying_price}
        )
        trade.events.append(asdict(trim_event))
        self.sync_all()

    def record_event(
        self,
        trade_id: str,
        timestamp: datetime.datetime,
        event_type: str,
        description: str,
        underlying_price: float = 0.0,
        option_price: float = 0.0,
        qty: int = 0,
        details: Optional[Dict[str, Any]] = None
    ):
        """Logs any intermediate milestone or decision (e.g. trailing stop move)."""
        trade = self.trades.get(trade_id)
        if not trade:
            return

        ev = TradeEvent(
            timestamp=timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            event_type=event_type,
            description=description,
            underlying_price=underlying_price,
            option_price=option_price,
            qty=qty,
            details=details or {}
        )
        trade.events.append(asdict(ev))
        self.sync_all()

    def close_trade(
        self,
        trade_id: str,
        exit_time: datetime.datetime,
        exit_underlying_price: float,
        exit_option_price: float,
        exit_reason: str,
        detailed_exit_reason: str,
        runner_pnl: float,
        remaining_qty: int,
        final_exit_qty: int = 0,
        mfe_points: float = 0.0,
        mae_points: float = 0.0,
        mfe_option_price: float = 0.0,
        mae_option_price: float = 0.0,
    ):
        """
        Logs the final trade exit decision, calculates complete financial results,
        and marks the trade as CLOSED.
        """
        trade = self.trades.get(trade_id)
        if not trade:
            return

        trade.exit_time = exit_time.strftime("%Y-%m-%d %H:%M:%S")
        trade.exit_underlying_price = round(exit_underlying_price, 2)
        trade.exit_option_price = round(exit_option_price, 2)
        trade.exit_reason = exit_reason
        trade.detailed_exit_reason = detailed_exit_reason
        trade.remaining_qty_exited = remaining_qty
        trade.final_exit_qty = final_exit_qty or remaining_qty
        trade.runner_pnl = round(runner_pnl, 2)
        trade.mfe_points = round(mfe_points, 2)
        trade.mae_points = round(mae_points, 2)
        trade.mfe_option_price = round(mfe_option_price, 2)
        trade.mae_option_price = round(mae_option_price, 2)

        # Total Net PnL = Banked Trim PnL + Runner PnL
        trade.total_net_pnl = round(trade.banked_trim_pnl + runner_pnl, 2)

        # Underlying points
        if trade.direction == "LONG":
            trade.underlying_points = round(exit_underlying_price - trade.entry_underlying_price, 2)
        else:
            trade.underlying_points = round(trade.entry_underlying_price - exit_underlying_price, 2)

        # Holding duration
        try:
            entry_dt = datetime.datetime.strptime(trade.entry_time, "%Y-%m-%d %H:%M:%S")
            trade.hold_duration_minutes = round((exit_time - entry_dt).total_seconds() / 60.0, 1)
        except Exception:
            trade.hold_duration_minutes = 0.0

        # Return % on total initial trade capital
        if trade.capital_invested > 0:
            trade.return_pct = round((trade.total_net_pnl / trade.capital_invested) * 100.0, 2)
        else:
            trade.return_pct = 0.0

        # Win / Loss / Breakeven determination
        trade.is_winner = trade.total_net_pnl > 0.0
        if trade.total_net_pnl > 0.0:
            trade.result = "WIN"
        elif trade.total_net_pnl < 0.0:
            trade.result = "LOSS"
        else:
            trade.result = "BREAKEVEN"

        # A stop-out means the setup failed, even when a trim left the trade
        # net positive (e.g. a runner stopped at breakeven after banking T1).
        trade.setup_failed = str(exit_reason).upper() in {
            "STOP_LOSS",
            "BLOWTHROUGH_STOP",
            "HARD_STOP",
            "MAX_LOSS_CAP",
            "5M_CLOSE_STOP",
        }

        trade.status = "CLOSED"

        # R-Multiple is anchored to the REAL dollar risk captured at entry.
        # Falling back to the thesis stop keeps old journals readable, but new
        # trades never divide by a fictional $0.10 stop again.
        if trade.planned_risk_dollars > 0:
            trade.r_multiple = round(trade.total_net_pnl / trade.planned_risk_dollars, 2)
        else:
            initial_stop_dist = abs(trade.entry_underlying_price - trade.initial_stop_price)
            risk_points = trade.initial_risk_points or initial_stop_dist
            planned_dollar_risk = (
                risk_points * 100.0 * 0.80 * trade.initial_contracts
            )
            if planned_dollar_risk > 0:
                trade.r_multiple = round(trade.total_net_pnl / planned_dollar_risk, 2)
            else:
                trade.r_multiple = 0.0

        exit_qty = trade.final_exit_qty
        exit_event = TradeEvent(
            timestamp=exit_time.strftime("%Y-%m-%d %H:%M:%S"),
            event_type="EXIT",
            description=(
                f"EXIT: Sold {exit_qty}x {trade.contract_symbol} @ ${exit_option_price:.2f} "
                f"(Underlying ${exit_underlying_price:.2f}). Reason: {exit_reason} ({detailed_exit_reason}). "
                f"Runner PnL: {format_dollar_pnl(runner_pnl)} | Total Net Trade PnL: {format_dollar_pnl(trade.total_net_pnl)}"
            ),
            underlying_price=exit_underlying_price,
            option_price=exit_option_price,
            qty=exit_qty,
            pnl=runner_pnl,
            details={
                "exit_reason": exit_reason,
                "detailed_reason": detailed_exit_reason,
                "total_net_pnl": trade.total_net_pnl,
                "return_pct": trade.return_pct
            }
        )
        trade.events.append(asdict(exit_event))
        self.sync_all()

    def format_trade_block(self, trade: TradeRecord) -> str:
        """Formats a single trade into an organized, human-readable journal block."""
        if trade.status == "OPEN":
            status_tag = "OPEN ⏳"
        elif trade.result == "WIN" and trade.setup_failed:
            status_tag = "WIN (SETUP FAILED) ⚠️"
        elif trade.result == "WIN":
            status_tag = "WIN ✅"
        elif trade.result == "LOSS":
            status_tag = "LOSS ❌"
        else:
            status_tag = "BREAKEVEN ⚪"

        pnl_str = f"{format_dollar_pnl(trade.total_net_pnl)} ({trade.return_pct:+.1f}%)" if trade.status == "CLOSED" else "Position Active"

        lines = [
            "=" * 100,
            f"TRADE #{trade.trade_number:03d} | {trade.symbol} | DIRECTION: {trade.direction} ({trade.contract_type}) | RESULT: {status_tag} | P&L: {pnl_str}",
            "=" * 100,
            f"  TRADE ID:            {trade.trade_id}",
            f"  STATUS:              {trade.status}",
            f"  DATE:                {trade.date}",
            f"  UNDERLYING ASSET:    {trade.symbol}",
            f"  OPTION CONTRACT:     {trade.contract_symbol} ({trade.contract_type})",
            f"  STRATEGY SETUP:      {trade.setup_type}",
            "",
            "  -- ENTRY DECISION & EXECUTION --",
            f"  • Entry Timestamp:   {trade.entry_time} ET",
            f"  • Action:            BUY TO OPEN {trade.initial_contracts} Contracts",
            f"  • Entry Reason:      {trade.entry_reason}",
            f"  • Retest Level:      ${trade.retest_level:.2f}",
            f"  • Underlying Price:  ${trade.entry_underlying_price:.2f} (Fill)",
            f"  • Option Fill Price: ${trade.entry_option_price:.2f} (${trade.entry_option_price*100:.2f}/contract)",
            f"  • Capital Invested:  ${trade.capital_invested:,.2f} total",
            f"  • Thesis Stop:       ${trade.initial_stop_price:.2f} (level -/+ buffer)",
            f"  • Hard 1R Stop:      ${trade.hard_stop_price:.2f} (capital protection)",
            f"  • Risk Unit (1R):    ${trade.initial_risk_points:.2f} pts | Planned Risk: {format_dollar_pnl(-trade.planned_risk_dollars)}",
            f"  • Current Stop:      ${trade.stop_price:.2f}",
            f"  • Target 1 (Trim):   ${trade.target_t1:.2f} (Morning HOD/LOD)",
            f"  • Target 2 (Runner): ${trade.target_t2:.2f} (2-3R / premarket extension)",
            "",
            "  -- POSITION LIFECYCLE & DECISION TIMELINE --"
        ]

        for ev in trade.events:
            ts = ev.get("timestamp", "").split()[-1] if ev.get("timestamp") else ""
            desc = ev.get("description", "")
            lines.append(f"  • [{ts}] {desc}")

        if trade.trimmed:
            lines.append(
                f"  • [TRIM SUMMARY] Banked {format_dollar_pnl(trade.banked_trim_pnl)} on {trade.trim_qty} contract(s) "
                f"at {trade.trim_time}. Stop raised to Breakeven (${trade.entry_underlying_price:.2f})."
            )

        if trade.status == "CLOSED":
            lines.extend([
                "",
                "  -- FINAL OUTCOME & RESULTS --",
                f"  • Trade Result:      {status_tag}",
                f"  • Exit Timestamp:    {trade.exit_time} ET",
                f"  • Exit Reason:       {trade.exit_reason}",
                f"  • Reason Details:    {trade.detailed_exit_reason}",
                f"  • Underlying Exit:   ${trade.exit_underlying_price:.2f} (Move: {trade.underlying_points:+.2f} pts)",
                f"  • Option Exit Price: ${trade.exit_option_price:.2f}",
                f"  • Setup Failed:      {'YES' if trade.setup_failed else 'NO'}",
                f"  • Timing:            {trade.hold_duration_minutes/60:.1f} hours",
                f"  • MFE / MAE:         +{trade.mfe_points:.2f} / -{trade.mae_points:.2f} pts",
                f"  • Option MFE / MAE:  ${trade.mfe_option_price:.2f} / ${trade.mae_option_price:.2f}",
                f"  • Hold Duration:     {trade.hold_duration_minutes:.1f} minutes",
                f"  • Banked Trim P&L:   {format_dollar_pnl(trade.banked_trim_pnl)}",
                f"  • Runner P&L:        {format_dollar_pnl(trade.runner_pnl)}",
                f"  • TOTAL NET P&L:     {format_dollar_pnl(trade.total_net_pnl)} ({trade.return_pct:+.2f}% on trade capital)",
                f"  • R-Multiple:        {trade.r_multiple:+.2f} R"
            ])
        else:
            lines.extend([
                "",
                "  -- STATUS --",
                "  • Position is currently LIVE in market. Monitoring targets, trailing stop, and exit conditions."
            ])

        lines.append("=" * 100)
        return "\n".join(lines)

    @staticmethod
    def _trade_day(trade: TradeRecord) -> str:
        """The day a trade's result belongs to (exit day for closed trades)."""
        if trade.status == "CLOSED" and trade.exit_time:
            return trade.exit_time[:10]
        return trade.date

    def get_stats(self, today_only: bool = False) -> Dict[str, Any]:
        """Calculates win rate, PnL, profit factor, and trade counts."""
        today_str = market_today().strftime("%Y-%m-%d")
        trades = list(self.trades.values())
        if today_only:
            trades = [t for t in trades if self._trade_day(t) == today_str]

        closed = [t for t in trades if t.status == "CLOSED"]
        wins = [t for t in closed if t.result == "WIN"]
        losses = [t for t in closed if t.result == "LOSS"]
        breakevens = [t for t in closed if t.result == "BREAKEVEN"]
        open_trades = [t for t in trades if t.status == "OPEN"]

        total_pnl = sum(t.total_net_pnl for t in closed)
        win_pnl = sum(t.total_net_pnl for t in wins)
        loss_pnl = abs(sum(t.total_net_pnl for t in losses))

        win_rate = (len(wins) / len(closed) * 100.0) if closed else 0.0
        profit_factor = (win_pnl / loss_pnl) if loss_pnl > 0 else (999.0 if win_pnl > 0 else 0.0)

        return {
            "total_trades": len(closed),
            "open": len(open_trades),
            "wins": len(wins),
            "losses": len(losses),
            "breakeven": len(breakevens),
            "win_rate": win_rate,
            "total_pnl": total_pnl,
            "win_pnl": win_pnl,
            "loss_pnl": loss_pnl,
            "profit_factor": profit_factor,
            "avg_trade": (total_pnl / len(closed)) if closed else 0.0
        }

    def get_recent_trades(self, limit: int = 10, today_only: bool = False) -> List[TradeRecord]:
        """Returns the most recent trades in descending order."""
        today_str = market_today().strftime("%Y-%m-%d")
        trades = list(self.trades.values())
        if today_only:
            trades = [t for t in trades if self._trade_day(t) == today_str]
        trades.sort(key=lambda t: t.trade_number, reverse=True)
        return trades[:limit]
