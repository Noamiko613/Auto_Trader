"""Terminal dashboard for the Webull futures bot (read-only, no API calls).

    python check_status.py              # refresh every 15 s (Ctrl+C to quit)
    python check_status.py --every 5
    python check_status.py --once

Reads logs/futures_trader.log, logs/futures_state.json,
logs/futures_trades.jsonl, logs/paper_account.json and logs/futures_trader.lock.
Performance is shown for the mode the bot runs in (PAPER or LIVE trades).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from src.futures.instruments import SPECS, is_trading_day, market_holidays, session_close  # noqa: E402

ET = ZoneInfo("America/New_York")
LOG_DIR = ROOT / "logs"
SPEC = SPECS["MNQ"]
LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ET (\w+) [\w.]+: (.*)$")
# Backtest reference (tools/backtest_futures.py, 1 MNQ, 2020-2026)
BT_WIN, BT_AVG, BT_TRADES_PER_DAY = 0.418, 16.40, 0.93

USE_COLOR = sys.stdout.isatty()
C = {"g": "\033[32m", "r": "\033[31m", "y": "\033[33m", "c": "\033[36m", "b": "\033[1m", "d": "\033[2m", "0": "\033[0m"}


def col(text, *codes) -> str:
    if not USE_COLOR:
        return str(text)
    return "".join(C[c] for c in codes) + str(text) + C["0"]


def money(x: float) -> str:
    s = f"${abs(x):,.2f}"
    return col(("+" if x >= 0 else "-") + s, "g" if x > 0 else "r" if x < 0 else "d")


# --------------------------------------------------------------------------- inputs
def daemon_running() -> bool:
    """True if another process holds logs/futures_trader.lock."""
    path = LOG_DIR / "futures_trader.lock"
    if not path.exists():
        return False
    try:
        fh = open(path, "a+")
    except OSError:
        return True
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            return False
        import fcntl
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    finally:
        fh.close()


def read_tail(path: Path, max_bytes: int = 400_000) -> list[str]:
    if not path.exists():
        return []
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes))
        return fh.read().decode("utf-8", "replace").splitlines()


def parse_log(lines: list[str]) -> list[tuple[dt.datetime, str, str]]:
    out = []
    for ln in lines:
        m = LINE_RE.match(ln)
        if m:
            out.append((dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"), m.group(2), m.group(3)))
    return out


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def load_trades(path: Path) -> list[dict]:
    rows = []
    for ln in read_tail(path, 5_000_000):
        try:
            rows.append(json.loads(ln))
        except ValueError:
            pass
    return rows


def workspace_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except Exception:
        return "?"


# --------------------------------------------------------------------------- report
def market_status(now: dt.datetime) -> str:
    d = now.date()
    if d.weekday() >= 5:
        return col("WEEKEND - no session", "d")
    if d in market_holidays(d.year):
        return col("MARKET HOLIDAY - no session", "d")
    o = dt.datetime.combine(d, SPEC.session_open)
    c = dt.datetime.combine(d, session_close(SPEC, d))
    if now < o:
        return col(f"PRE-OPEN - session starts in {fmt_td(o - now)}", "y")
    if now < c:
        return col(f"SESSION OPEN - closes {c:%H:%M} ({fmt_td(c - now)} left)", "g", "b")
    return col("SESSION CLOSED for today", "d")


def next_check(now: dt.datetime) -> str:
    d = now.date()
    if not is_trading_day(d):
        return "-"
    close = dt.datetime.combine(d, session_close(SPEC, d))
    t = dt.datetime.combine(d, dt.time(10, 0))
    while t < close - dt.timedelta(minutes=1):
        if t > now:
            return f"{t:%H:%M} ({fmt_td(t - now)})"
        t += dt.timedelta(minutes=30)
    return "none left today"


def fmt_td(td: dt.timedelta) -> str:
    s = int(td.total_seconds())
    h, m = divmod(s // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s"


def kv(msg: str, key: str) -> str:
    m = re.search(rf"\b{key}=(\S+)", msg)
    return m.group(1) if m else "?"


def perf(trades: list[dict], since: dt.date | None = None) -> dict:
    t = [r for r in trades if since is None or dt.date.fromisoformat(r["date"]) >= since]
    pnl = [float(r.get("pnl_usd", 0)) for r in t]
    wins, losses = [p for p in pnl if p > 0], [p for p in pnl if p <= 0]
    eq, peak, dd = 0.0, 0.0, 0.0
    for p in pnl:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {"n": len(t), "net": sum(pnl), "win": len(wins) / len(t) if t else 0.0,
            "avg": sum(pnl) / len(t) if t else 0.0,
            "avg_w": sum(wins) / len(wins) if wins else 0.0, "avg_l": sum(losses) / len(losses) if losses else 0.0,
            "pf": (sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else float("inf") if wins else 0.0,
            "dd": dd, "best": max(pnl) if pnl else 0.0, "worst": min(pnl) if pnl else 0.0,
            "days": len({r["date"] for r in t})}


def build_report(now: dt.datetime, running: bool, events: list, state: dict, trades: list[dict],
                 head: str, width: int = 78, paper: dict | None = None) -> str:
    L: list[str] = []
    bar = "=" * width
    L += [col(bar, "c"), col(" WEBULL FUTURES BOT  -  noise-area momentum (QQQ signal -> MNQ)", "b"),
          f" {now:%a %b %d %Y  %H:%M:%S} ET    {market_status(now)}", col(bar, "c")]

    # ---- daemon
    starts = [e for e in events if e[2].startswith("STARTUP")]
    start = starts[-1] if starts else None
    after = [e for e in events if start is None or e[0] >= start[0]]
    beats = [e for e in after if e[2].startswith("HEARTBEAT")]
    L.append(col(" DAEMON", "b"))
    if running:
        L.append(f"   Status      {col('RUNNING', 'g', 'b')}")
    else:
        L.append(f"   Status      {col('STOPPED', 'r', 'b')}   start it:  start_futures_trader.bat  (paper; --live = real)")
    mode = None
    if start:
        msg = start[2]
        mode = kv(msg, "mode")
        mode = "PAPER" if mode == "DRY-RUN" else mode
        code = kv(msg, "code")
        L.append(f"   Mode        {col(mode, 'y' if mode == 'PAPER' else 'r', 'b')}   contract {kv(msg, 'contract')}"
                 f"   signal {kv(msg, 'signal')}   orders {kv(msg, 'orders')}")
        warn = "" if code == head else col(f"  (workspace is {head} - restart to load it)", "y")
        L.append(f"   Code        {code}{warn}   started {start[0]:%b %d %H:%M}")
    else:
        L.append(col("   No STARTUP line in logs/futures_trader.log yet.", "d"))
    if beats:
        age = now - beats[-1][0]
        stale = running and age > dt.timedelta(minutes=7)
        L.append(f"   Heartbeat   {beats[-1][0]:%H:%M:%S} ({fmt_td(age)} ago)"
                 + (col("  STALE - check the bot window", "r") if stale else ""))
        if running:
            hb = beats[-1][2]
            st = kv(hb, "state")
            if st == "IDLE":
                nxt = kv(hb, "next")
                why = kv(hb, "idle").replace("_", " ")
                try:
                    nxt = f"{dt.datetime.fromisoformat(nxt):%a %b %d %H:%M} ET"
                except ValueError:
                    pass
                L.append(f"   Activity    {col('SLEEPING', 'd', 'b')}{'' if why == '?' else f' ({why})'}"
                         f" - no market data until {nxt}")
            elif st == "ACTIVE":
                L.append(f"   Activity    {col('WATCHING THE MARKET', 'g', 'b')} - checks every minute")

    # ---- paper account
    if mode == "PAPER" and paper:
        bal, startb = float(paper.get("balance", 0)), float(paper.get("start_balance", 0))
        ret = (bal / startb - 1) if startb else 0.0
        L.append(col(" PAPER ACCOUNT (simulated, logs/paper_account.json)", "b"))
        L.append(f"   Balance     {col(f'${bal:,.2f}', 'b')}   start ${startb:,.2f}   net {money(bal - startb)}"
                 f" ({ret:+.2%})   fees ${float(paper.get('fees_paid', 0)):,.2f}")
        pos = paper.get("positions") or {}
        if pos:
            L.append("   Holding     " + ", ".join(f"{q:+d} {k} @ {a}" for k, (q, a) in pos.items()))
        L.append(col(f"   since {paper.get('created', '?')}   updated {paper.get('updated', '?')}", "d"))

    # ---- today
    today = now.date()
    todays = [e for e in after if e[0].date() == today]
    L.append(col(" TODAY", "b"))
    prep = [e for e in todays if e[2].startswith("PREPARED")]
    no_trade = [e for e in todays if e[2].startswith("NO TRADE")]
    if prep:
        m = prep[-1][2]
        L.append(f"   Prepared    prev close {kv(m, 'prev_close')}   daily vol {kv(m, 'daily_vol')}"
                 f"   equity ${kv(m, 'equity')}")
    if no_trade:
        L.append(col(f"   {no_trade[-1][2]}", "y"))
    st_today = state.get("date") == str(today)
    if st_today and state.get("side"):
        side = "LONG" if state["side"] > 0 else "SHORT"
        L.append(f"   Position    {col(side, 'g' if side == 'LONG' else 'r', 'b')} {state.get('qty')} "
                 f"{state.get('symbol')} @ {state.get('entry_price')}   (QQQ {state.get('signal_entry')})"
                 f"   since {str(state.get('entry_time', ''))[11:16]}")
        L.append(col("               open P&L: see Webull (dashboard makes no API calls)", "d"))
    else:
        L.append(f"   Position    {col('FLAT', 'd')}")
    realized = float(state.get("realized_today", 0.0)) if st_today else 0.0
    L.append(f"   Realized    {money(realized)}   trades today "
             f"{sum(1 for r in trades if r.get('date') == str(today))}"
             f"   next decision {next_check(now)}"
             + (col("   DAY DONE", "d") if st_today and state.get("done_for_day") else ""))
    sigs = [e for e in todays if e[2].startswith("SIGNAL")]
    if sigs:
        m = sigs[-1][2]
        L.append(f"   Last signal {sigs[-1][0]:%H:%M}  {m[7:90]}")
    skips = [e for e in todays if e[2].startswith("ENTRY SKIPPED")]
    if skips:
        L.append(col(f"   Last skip   {skips[-1][0]:%H:%M}  {skips[-1][2][15:90]}", "y"))

    # ---- performance (only the trades of the mode the bot runs in)
    if mode in ("PAPER", "LIVE"):
        trades = [r for r in trades if r.get("mode", mode) == mode]
    L.append(col(f" PERFORMANCE - {mode or 'all'} trades (net of est. fees, logs/futures_trades.jsonl)", "b"))
    if not trades:
        L.append(col("   No closed trades yet.", "d"))
    else:
        monday = today - dt.timedelta(days=today.weekday())
        rows = [("All time", perf(trades)), ("This month", perf(trades, today.replace(day=1))),
                ("This week", perf(trades, monday))]
        L.append(col(f"   {'':<11}{'trades':>7}{'win%':>7}{'net':>13}{'avg':>11}{'max DD':>12}", "d"))
        for name, p in rows:
            L.append(f"   {name:<11}{p['n']:>7}{p['win']:>7.0%}{money(p['net']):>22}{p['avg']:>11.2f}{p['dd']:>12.2f}"
                     if USE_COLOR else
                     f"   {name:<11}{p['n']:>7}{p['win']:>7.0%}{money(p['net']):>13}{p['avg']:>11.2f}{p['dd']:>12.2f}")
        a = rows[0][1]
        pf = "inf" if a["pf"] == float("inf") else f"{a['pf']:.2f}"
        L.append(f"   Avg win {a['avg_w']:.2f}   avg loss {a['avg_l']:.2f}   profit factor {pf}"
                 f"   best {a['best']:.2f}   worst {a['worst']:.2f}")
        L.append(col(f"   Backtest reference: win {BT_WIN:.0%}, avg ${BT_AVG:.2f}/trade, ~{BT_TRADES_PER_DAY:.1f} trades/session."
                     f" Judge after 30+ trades.", "d"))
        L.append(col(f"   {'date':<11}{'side':<6}{'qty':>4}{'entry':>11}{'exit':>11}  {'reason':<14}{'P&L':>10}", "d"))
        for r in trades[-8:]:
            L.append(f"   {r['date']:<11}{r['side']:<6}{r['qty']:>4}{r['entry_price']:>11.2f}{r['exit_price']:>11.2f}"
                     f"  {r['exit_reason']:<14}{money(float(r['pnl_usd']))}")

    # ---- events
    L.append(col(" RECENT EVENTS", "b"))
    keys = ("ENTERED", "EXITED", "ENTRY", "SIGNAL", "NO TRADE", "DAY DONE", "ADOPTED", "PREPARED", "EXIT INCOMPLETE")
    rec = [e for e in after if e[1] in ("ERROR", "CRITICAL") or e[2].startswith(keys) or
           (e[1] == "WARNING" and not e[2].startswith("HEARTBEAT"))][-8:]
    if not rec:
        L.append(col("   none yet", "d"))
    for ts, lvl, msg in rec:
        c = "r" if lvl in ("ERROR", "CRITICAL") else "y" if lvl == "WARNING" else "0"
        L.append(col(f"   {ts:%m-%d %H:%M}  {msg[:width - 17]}", c))
    errs = [e for e in after if e[1] in ("ERROR", "CRITICAL") and e[0].date() == today]
    if errs:
        L.append(col(f"   {len(errs)} error(s) today - see logs/futures_trader.log", "r", "b"))
    L.append(col(bar, "c"))
    return "\n".join(L)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--every", type=float, default=15.0, help="refresh seconds")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    if os.name == "nt":
        os.system("")  # enable ANSI colours in Windows consoles
    while True:
        now = dt.datetime.now(ET).replace(tzinfo=None)
        try:
            report = build_report(now, daemon_running(), parse_log(read_tail(LOG_DIR / "futures_trader.log")),
                                  load_json(LOG_DIR / "futures_state.json"),
                                  load_trades(LOG_DIR / "futures_trades.jsonl"), workspace_commit(),
                                  paper=load_json(LOG_DIR / "paper_account.json"))
        except Exception as exc:  # never die on a half-written file; try again next refresh
            report = col(f" {now:%H:%M:%S} dashboard could not read the logs ({exc!r}); retrying", "r")
        if a.once:
            print(report)
            return
        sys.stdout.write("\033[2J\033[H" if USE_COLOR else "\n" * 3)
        print(report)
        print(col(f" refreshing every {a.every:g}s - Ctrl+C to quit", "d"))
        try:
            time.sleep(a.every)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
