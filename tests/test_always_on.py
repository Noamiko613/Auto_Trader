"""Always-on daemon: trading calendar, idle scheduling, fees, paper account, paper-by-default."""
from __future__ import annotations

import datetime as dt
import json

import pytest

import check_status as cs
import run_futures_trader as rft
from src.futures.broker import PaperBroker
from src.futures.instruments import is_trading_day, market_holidays, next_trading_day
from tests.test_futures_bot import (MNQ, RATIO, TODAY, NoBookBroker, SignalData, drive_free,
                                    make_free_engine, scenario)


def test_market_holidays_match_nyse_calendar():
    assert market_holidays(2026) == {dt.date(2026, m, d) for m, d in
                                     ((1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19), (7, 3), (9, 7),
                                      (11, 26), (12, 25))}
    assert dt.date(2027, 3, 26) in market_holidays(2027)          # Good Friday 2027
    assert dt.date(2027, 12, 24) in market_holidays(2027)         # Christmas on Saturday -> Friday
    assert dt.date(2027, 12, 31) not in market_holidays(2027)     # Sat New Year is not moved back
    assert not is_trading_day(dt.date(2026, 12, 5))               # Saturday
    assert next_trading_day(dt.date(2026, 11, 25)) == dt.date(2026, 11, 27)   # skips Thanksgiving
    assert next_trading_day(dt.date(2026, 12, 4)) == dt.date(2026, 12, 7)     # Fri -> Mon


def test_engine_sleeps_off_hours_without_market_data(tmp_path):
    sig = SignalData(scenario())
    fb = NoBookBroker(sig)
    eng, clock = make_free_engine(tmp_path, sig, fb)
    night = dt.datetime.combine(TODAY, dt.time(3, 0))
    for now in (night, dt.datetime(2026, 11, 21, 11, 0), dt.datetime(2026, 11, 26, 11, 0)):  # night, Sat, holiday
        clock["now"] = sig.now = fb.now = now
        eng.step(now)
    assert sig.calls == [] and eng.day is None                    # no Webull calls while idle
    assert eng.next_wake(night) == dt.datetime.combine(TODAY, dt.time(9, 10))
    assert eng.next_wake(dt.datetime(2026, 11, 21, 11, 0)) == dt.datetime(2026, 11, 23, 9, 10)
    # Prepares 20 minutes before the open, then is active until the day is done.
    drive_free(eng, sig, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 10)),
               dt.datetime.combine(TODAY, dt.time(16, 1)))
    assert sig.calls and eng.done_for_day
    assert eng.next_wake(dt.datetime.combine(TODAY, dt.time(16, 5))) == dt.datetime(2026, 11, 19, 9, 10)


def test_engine_stays_active_while_a_trade_is_open(tmp_path):
    sig = SignalData(scenario())
    fb = NoBookBroker(sig)
    eng, clock = make_free_engine(tmp_path, sig, fb)
    drive_free(eng, sig, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)),
               dt.datetime.combine(TODAY, dt.time(10, 1)))
    assert eng.trade is not None
    assert eng.next_wake(dt.datetime.combine(TODAY, dt.time(10, 2))) is None


def test_journal_net_of_fees_and_tagged_with_mode(tmp_path):
    sig = SignalData(scenario(reverse_at=150))
    fb = NoBookBroker(sig)
    eng, clock = make_free_engine(tmp_path, sig, fb, fee_per_side=0.62, mode="PAPER")
    drive_free(eng, sig, fb, clock, dt.datetime.combine(TODAY, dt.time(9, 25)),
               dt.datetime.combine(TODAY, dt.time(16, 1)))
    rows = [json.loads(x) for x in (tmp_path / "futures_trades.jsonl").read_text().splitlines()]
    for row in rows:
        assert row["mode"] == "PAPER" and row["fees_usd"] == 1.24
        assert row["pnl_usd"] == pytest.approx(row["gross_usd"] - 1.24, abs=0.011)
    assert eng.realized_today == pytest.approx(sum(r["pnl_usd"] for r in rows), abs=0.03)


def test_paper_account_persists_balance_fees_and_position(tmp_path):
    path = tmp_path / "paper_account.json"
    px = {"v": 25_000.0}
    pb = PaperBroker(None, 2.0, 25_000, price_fn=lambda: px["v"], slippage=0.25, fee_per_side=0.62,
                     state_path=path)
    pb.place("MNQZ6", +1, 1, "MARKET")                            # buy 25000.25
    # Restart mid-trade: the open position and fees survive.
    pb2 = PaperBroker(None, 2.0, 99_999, price_fn=lambda: px["v"], slippage=0.25, fee_per_side=0.62,
                      state_path=path)
    assert pb2.position("MNQZ6") == (1, 25_000.25) and pb2.start_balance == 25_000
    px["v"] = 25_100.0
    pb2.place("MNQZ6", -1, 1, "MARKET")                           # sell 25099.75 -> +99.5 pts = $199
    expect = 25_000 + 99.5 * 2 - 1.24
    assert pb2.equity() == pytest.approx(expect) and pb2.fees_paid == pytest.approx(1.24)
    saved = json.loads(path.read_text())
    assert saved["balance"] == pytest.approx(expect) and saved["positions"] == {}
    assert PaperBroker(None, 2.0, 10_000, state_path=path, reset=True).equity() == 10_000


def test_paper_is_the_default_and_live_needs_a_flag():
    assert not rft.parse_args([]).live
    assert rft.parse_args(["--live"]).live
    assert rft.parse_args(["--dry-run"]).dry_run
    with pytest.raises(SystemExit) as e:
        rft.main(["--live", "--dry-run"])
    assert e.value.code == rft.EXIT_CONFIG


def test_dashboard_paper_account_sleeping_and_mode_filter():
    cs.USE_COLOR = False
    log = cs.parse_log([
        "2026-12-02 08:00:00 ET INFO futures: STARTUP code=abc mode=PAPER root=MNQ contract=MNQZ6 signal=QQQ",
        "2026-12-02 08:00:01 ET INFO futures: HEARTBEAT state=IDLE next=2026-12-02T09:10 day=None idle=before_pre-open",
    ])
    trades = [{"date": "2026-12-01", "side": "LONG", "qty": 1, "entry_price": 1.0, "exit_price": 1.0,
               "exit_reason": "EOD_FLATTEN", "pnl_usd": 50.0, "mode": "PAPER"},
              {"date": "2026-12-01", "side": "LONG", "qty": 1, "entry_price": 1.0, "exit_price": 1.0,
               "exit_reason": "EOD_FLATTEN", "pnl_usd": -999.0, "mode": "LIVE"}]
    paper = {"start_balance": 25000, "balance": 25050, "fees_paid": 1.24, "positions": {},
             "created": "2026-12-01 20:00", "updated": "2026-12-01 16:00:00"}
    r = cs.build_report(dt.datetime(2026, 12, 2, 8, 1), True, log, {}, trades, "abc", paper=paper)
    assert "SLEEPING (before pre-open)" in r and "Wed Dec 02 09:10 ET" in r
    assert "Balance     $25,050.00" in r and "+0.20%" in r
    assert "PAPER trades" in r and "+$50.00" in r and "999" not in r
    assert "MARKET HOLIDAY" in cs.market_status(dt.datetime(2026, 12, 25, 11, 0))
