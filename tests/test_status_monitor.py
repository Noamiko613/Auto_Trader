import datetime
from zoneinfo import ZoneInfo

import check_status


ET = ZoneInfo("America/New_York")


def _ts(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def test_daemon_status_ignores_heartbeat_before_latest_startup(tmp_path):
    now = datetime.datetime.now(ET).replace(tzinfo=None)
    old = now - datetime.timedelta(hours=1)
    current = now - datetime.timedelta(seconds=10)

    log = tmp_path / "live.log"
    log.write_text(
        f"[{_ts(old)}] STARTUP code=oldcode risk_budget=100\n"
        f"[{_ts(old + datetime.timedelta(seconds=5))}] "
        "HEARTBEAT [MARKET OPEN] - States: QQQ:IDLE\n"
        f"[{_ts(current)}] STARTUP code=newcode risk_budget=200.0 max_contracts=3\n"
        f"[{_ts(current + datetime.timedelta(seconds=1))}] "
        "[QQQ] Seeded 10 completed bars\n",
        encoding="utf-8",
    )

    info = check_status.get_daemon_status(str(log))

    assert info["status"] == "ACTIVE"
    assert info["code"] == "newcode"
    assert info["config"]["risk_budget"] == "200.0"
    # The heartbeat belonged to the previous process and must not be shown as
    # the current daemon's state.
    assert info["latest_heartbeat"] is None


def test_daemon_status_finds_startup_beyond_short_tail(tmp_path):
    now = datetime.datetime.now(ET).replace(tzinfo=None)
    startup = now - datetime.timedelta(hours=2)
    lines = [
        f"[{_ts(startup)}] STARTUP code=longrun mode=paper "
        "risk_budget=200.0 max_gap=0.03\n"
    ]
    # A multi-day run has far more than 500 heartbeat/seed lines.
    for i in range(1200):
        ts = now - datetime.timedelta(minutes=30) + datetime.timedelta(seconds=i)
        lines.append(f"[{_ts(ts)}] [QQQ] seed line {i}\n")
    lines.append(f"[{_ts(now - datetime.timedelta(seconds=5))}] "
                 "HEARTBEAT [MARKET OPEN] - States: QQQ:IDLE\n")

    log = tmp_path / "live.log"
    log.write_text("".join(lines), encoding="utf-8")

    info = check_status.get_daemon_status(str(log))

    assert info["status"] == "ACTIVE"
    assert info["code"] == "longrun"
    assert info["config"]["max_gap"] == "0.03"
    assert info["latest_heartbeat"].startswith("HEARTBEAT")


def test_daemon_status_reads_heartbeat_after_startup(tmp_path):
    now = datetime.datetime.now(ET).replace(tzinfo=None)

    log = tmp_path / "live.log"
    log.write_text(
        f"[{_ts(now - datetime.timedelta(seconds=20))}] "
        "STARTUP code=abc123 mode=paper risk_budget=200.0\n"
        f"[{_ts(now - datetime.timedelta(seconds=5))}] "
        "HEARTBEAT [MARKET CLOSED] - States: QQQ:IDLE\n",
        encoding="utf-8",
    )

    info = check_status.get_daemon_status(str(log))

    assert info["status"] == "ACTIVE"
    assert info["code"] == "abc123"
    assert info["latest_heartbeat"].startswith("HEARTBEAT")
