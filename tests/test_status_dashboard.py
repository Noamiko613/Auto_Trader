"""Dashboard (check_status.py) renders from logs/state/journal without API calls."""
import datetime as dt

import check_status as cs

LOG = """2026-12-02 09:20:03 ET INFO futures: STARTUP code=abc1234 mode=LIVE root=MNQ contract=MNQZ6 signal=QQQ orders=MARKET
2026-12-01 15:00:00 ET INFO futures: HEARTBEAT day=2026-12-01 old process
2026-12-02 10:00:05 ET INFO futures.engine: ENTERED MNQZ6 LONG x1 @ 25289.25 (signal QQQ @ 616.80)
2026-12-02 10:40:00 ET ERROR futures.engine: EXIT INCOMPLETE: 1 contracts still open on MNQZ6 -- check the broker""".splitlines()


def test_report_running_with_position_errors_and_stats():
    cs.USE_COLOR = False
    now = dt.datetime(2026, 12, 2, 11, 0)
    state = {"date": "2026-12-02", "symbol": "MNQZ6", "side": 1, "qty": 1, "entry_price": 25289.25,
             "signal_entry": 616.8, "entry_time": "2026-12-02T10:00:05", "realized_today": 0.0}
    trades = [{"date": "2026-12-01", "side": "SHORT", "qty": 1, "entry_price": 1.0, "exit_price": 1.0,
               "exit_reason": "EOD_FLATTEN", "pnl_usd": 100.0},
              {"date": "2026-12-01", "side": "LONG", "qty": 1, "entry_price": 1.0, "exit_price": 1.0,
               "exit_reason": "TRAIL_LONG", "pnl_usd": -40.0}]
    r = cs.build_report(now, True, cs.parse_log(LOG), state, trades, "def5678")
    assert "RUNNING" in r
    assert "LIVE" in r and "restart to load it" in r          # running code != workspace
    assert "LONG 1 MNQZ6 @ 25289.25" in r
    assert "Heartbeat" not in r                               # pre-STARTUP heartbeat ignored
    assert "1 error(s) today" in r
    assert "+$60.00" in r and "50%" in r
    assert "next decision 11:30" in r


def test_report_stopped_and_empty():
    cs.USE_COLOR = False
    r = cs.build_report(dt.datetime(2026, 12, 5, 12, 0), False, [], {}, [], "x")
    assert "STOPPED" in r and "WEEKEND" in r and "No closed trades yet" in r


def test_perf_drawdown_and_profit_factor():
    p = cs.perf([{"date": "2026-12-01", "pnl_usd": v} for v in (100, -50, -80, 200)])
    assert p["dd"] == -130 and round(p["pf"], 2) == round(300 / 130, 2) and p["win"] == 0.5
