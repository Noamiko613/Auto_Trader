import json
import os
import datetime


def generate_dashboard_html(
    starting_balance: float,
    runs_data: list,
    all_trades: list,
    output_path: str = "reports/dashboard.html"
):
    """
    Generates a standalone, beautiful HTML dashboard with starting balance,
    final balance, category breakdowns, equity curve, and detailed trade log.
    """
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    # Compute overall totals across all runs
    total_trades = len(all_trades)
    winners = [t for t in all_trades if t.get("is_winner", False)]
    losers = [t for t in all_trades if not t.get("is_winner", False)]
    win_count = len(winners)
    loss_count = len(losers)
    win_rate = (win_count / total_trades * 100.0) if total_trades > 0 else 0.0

    total_net_pnl = sum(t.get("option_net_pnl", 0.0) for t in all_trades)
    final_balance = starting_balance + total_net_pnl
    return_pct = (total_net_pnl / starting_balance * 100.0) if starting_balance > 0 else 0.0

    total_win_dollars = sum(t.get("option_net_pnl", 0.0) for t in winners)
    total_loss_dollars = abs(sum(t.get("option_net_pnl", 0.0) for t in losers))
    profit_factor = (total_win_dollars / total_loss_dollars) if total_loss_dollars > 0 else (float("inf") if total_win_dollars > 0 else 0.0)

    avg_win = (total_win_dollars / win_count) if win_count > 0 else 0.0
    avg_loss = (total_loss_dollars / loss_count) if loss_count > 0 else 0.0
    realized_r = (avg_win / avg_loss) if avg_loss > 0 else 0.0

    # Aggregate by Setup Category (A+ vs Type A vs Type B)
    categories = {}
    for t in all_trades:
        stype = t.get("setup_type", "UNKNOWN")
        if stype not in categories:
            categories[stype] = {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "win_dollars": 0.0, "loss_dollars": 0.0}
        categories[stype]["trades"] += 1
        pnl = t.get("option_net_pnl", 0.0)
        categories[stype]["net_pnl"] += pnl
        if t.get("is_winner", False):
            categories[stype]["wins"] += 1
            categories[stype]["win_dollars"] += pnl
        else:
            categories[stype]["losses"] += 1
            categories[stype]["loss_dollars"] += abs(pnl)

    for stype, d in categories.items():
        d["win_rate"] = (d["wins"] / d["trades"] * 100.0) if d["trades"] > 0 else 0.0
        d["pf"] = (d["win_dollars"] / d["loss_dollars"]) if d["loss_dollars"] > 0 else (float("inf") if d["win_dollars"] > 0 else 0.0)
        d["avg_win"] = (d["win_dollars"] / d["wins"]) if d["wins"] > 0 else 0.0
        d["avg_loss"] = (d["loss_dollars"] / d["losses"]) if d["losses"] > 0 else 0.0

    # Build Equity Curve Points
    equity = starting_balance
    equity_curve = [{"trade": 0, "balance": starting_balance, "date": "Start"}]
    for i, t in enumerate(all_trades, 1):
        equity += t.get("option_net_pnl", 0.0)
        equity_curve.append({
            "trade": i,
            "balance": round(equity, 2),
            "date": str(t.get("date", f"T{i}"))
        })

    # Prepare SVG Equity Curve
    min_bal = min(pt["balance"] for pt in equity_curve)
    max_bal = max(pt["balance"] for pt in equity_curve)
    bal_range = max(max_bal - min_bal, 100.0)
    w, h = 900, 260
    pad_l, pad_r, pad_t, pad_b = 60, 20, 20, 30
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    svg_points = []
    n_pts = len(equity_curve)
    for idx, pt in enumerate(equity_curve):
        x = pad_l + (idx / (n_pts - 1) if n_pts > 1 else 0.5) * plot_w
        y = pad_t + plot_h - ((pt["balance"] - min_bal) / bal_range) * plot_h
        svg_points.append(f"{x:.1f},{y:.1f}")

    svg_polyline = " ".join(svg_points)

    html_content = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Premarket Retest Strategy — Performance Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Libre+Franklin:wght@400;600;700;800;900&family=IBM+Plex+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg: #0d1117;
      --card-bg: #161b22;
      --card-border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --green: #2ea043;
      --green-bg: #12352a;
      --red: #f85149;
      --red-bg: #3d211d;
      --amber: #d29922;
      --amber-bg: #382810;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg);
      color: var(--text);
      font-family: "Libre Franklin", -apple-system, sans-serif;
      padding: 30px 20px 80px;
      line-height: 1.5;
    }}
    .wrap {{ max-width: 1200px; margin: 0 auto; }}
    header {{ margin-bottom: 28px; border-bottom: 1px solid var(--card-border); padding-bottom: 18px; display: flex; justify-content: space-between; align-items: flex-end; flex-wrap: wrap; gap: 14px; }}
    h1 {{ font-size: 28px; font-weight: 800; letter-spacing: -0.02em; }}
    .subtitle {{ color: var(--muted); font-size: 14px; margin-top: 4px; }}
    .badge {{ font-family: "IBM Plex Mono", monospace; font-size: 11px; padding: 3px 8px; border-radius: 999px; background: #21262d; border: 1px solid var(--card-border); color: var(--accent); }}

    /* KPI Grid */
    .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px; margin-bottom: 28px; }}
    .kpi {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 8px; padding: 16px 18px; }}
    .kpi-lbl {{ font-size: 12px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi-val {{ font-family: "IBM Plex Mono", monospace; font-size: 26px; font-weight: 800; margin-top: 6px; }}
    .kpi-val.pos {{ color: var(--green); }}
    .kpi-val.neg {{ color: var(--red); }}
    .kpi-sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}

    /* Charts & Panels */
    .panel {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 8px; padding: 20px; margin-bottom: 28px; }}
    .panel-head {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 16px; border-bottom: 1px solid var(--card-border); padding-bottom: 10px; }}
    .panel-head h2 {{ font-size: 18px; font-weight: 800; }}
    .chart-box svg {{ width: 100%; height: auto; display: block; }}

    /* Tables */
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ padding: 10px 14px; text-align: left; border-bottom: 1px solid var(--card-border); }}
    th {{ font-size: 12px; font-weight: 700; text-transform: uppercase; color: var(--muted); letter-spacing: 0.05em; background: #21262d; }}
    td.num, th.num {{ text-align: right; font-family: "IBM Plex Mono", monospace; }}
    tr:hover td {{ background: rgba(255, 255, 255, 0.02); }}
    .tag {{ font-family: "IBM Plex Mono", monospace; font-size: 11px; padding: 2px 7px; border-radius: 4px; font-weight: 600; }}
    .tag.a-plus {{ background: var(--green-bg); color: var(--green); border: 1px solid var(--green); }}
    .tag.type-a {{ background: var(--amber-bg); color: var(--amber); border: 1px solid var(--amber); }}
    .tag.type-b {{ background: #1c2f47; color: #58a6ff; border: 1px solid #58a6ff; }}
    .tag.win {{ background: var(--green-bg); color: var(--green); }}
    .tag.loss {{ background: var(--red-bg); color: var(--red); }}

    /* Category Cards */
    .cat-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; margin-bottom: 16px; }}
    .cat-card {{ background: #21262d; border: 1px solid var(--card-border); border-radius: 6px; padding: 16px; }}
    .cat-title {{ font-size: 15px; font-weight: 800; display: flex; justify-content: space-between; margin-bottom: 10px; }}
    .cat-metric {{ display: flex; justify-content: space-between; font-size: 13.5px; padding: 4px 0; border-bottom: 1px dashed rgba(255,255,255,0.08); }}
    .cat-metric:last-child {{ border-bottom: none; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>Premarket Retest Strategy Dashboard</h1>
        <div class="subtitle">Multi-Asset & Category Backtesting Pipeline · Generated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M ET')}</div>
      </div>
      <div>
        <span class="badge">Backtrader Engine</span>
        <span class="badge">Realistic Friction Model</span>
      </div>
    </header>

    <!-- Top KPI Row -->
    <div class="kpi-grid">
      <div class="kpi">
        <div class="kpi-lbl">Starting Balance</div>
        <div class="kpi-val">${starting_balance:,.2f}</div>
        <div class="kpi-sub">Initial Capital</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">Final Balance</div>
        <div class="kpi-val {'pos' if final_balance >= starting_balance else 'neg'}">${final_balance:,.2f}</div>
        <div class="kpi-sub">Net Return: {'+' if return_pct >= 0 else ''}{return_pct:.2f}%</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">Total Net Profit</div>
        <div class="kpi-val {'pos' if total_net_pnl >= 0 else 'neg'}">{'+' if total_net_pnl >= 0 else ''}${total_net_pnl:,.2f}</div>
        <div class="kpi-sub">{total_trades} Total Trades</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">Win Rate</div>
        <div class="kpi-val {'pos' if win_rate >= 50 else 'neg'}">{win_rate:.1f}%</div>
        <div class="kpi-sub">{win_count} Wins / {loss_count} Losses</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">Profit Factor</div>
        <div class="kpi-val {'pos' if profit_factor >= 1.5 else ''}">{profit_factor:.2f}</div>
        <div class="kpi-sub">Payoff: {realized_r:.2f} : 1</div>
      </div>
    </div>

    <!-- Equity Curve -->
    <div class="panel">
      <div class="panel-head">
        <h2>Cumulative Equity Curve</h2>
        <span style="font-size:13px;color:var(--muted)">Account Growth Across All Pipeline Trades</span>
      </div>
      <div class="chart-box">
        <svg viewBox="0 0 {w} {h}" role="img">
          <!-- Grid lines -->
          <line x1="{pad_l}" y1="{pad_t}" x2="{w - pad_r}" y2="{pad_t}" stroke="#30363d" stroke-dasharray="4 4" />
          <line x1="{pad_l}" y1="{pad_t + plot_h/2}" x2="{w - pad_r}" y2="{pad_t + plot_h/2}" stroke="#30363d" stroke-dasharray="4 4" />
          <line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{w - pad_r}" y2="{pad_t + plot_h}" stroke="#30363d" />
          <!-- Y-axis Labels -->
          <text x="{pad_l - 8}" y="{pad_t + 4}" font-size="11" fill="var(--muted)" text-anchor="end" font-family="IBM Plex Mono">${max_bal:,.0f}</text>
          <text x="{pad_l - 8}" y="{pad_t + plot_h/2 + 4}" font-size="11" fill="var(--muted)" text-anchor="end" font-family="IBM Plex Mono">${(min_bal + max_bal)/2:,.0f}</text>
          <text x="{pad_l - 8}" y="{pad_t + plot_h + 4}" font-size="11" fill="var(--muted)" text-anchor="end" font-family="IBM Plex Mono">${min_bal:,.0f}</text>
          <!-- Polyline -->
          <polyline fill="none" stroke="var(--accent)" stroke-width="2.5" stroke-linejoin="round" points="{svg_polyline}" />
        </svg>
      </div>
    </div>

    <!-- Category Hierarchy Performance -->
    <div class="panel">
      <div class="panel-head">
        <h2>Setup Category Hierarchy Analysis</h2>
        <span style="font-size:13px;color:var(--muted)">A+ Confluence vs Type A vs Type B</span>
      </div>
      <div class="cat-grid">
"""

    for stype, d in sorted(categories.items()):
        badge_cls = "a-plus" if "A_PLUS" in stype else ("type-b" if "TYPE_B" in stype else "type-a")
        html_content += f"""
        <div class="cat-card">
          <div class="cat-title">
            <span class="tag {badge_cls}">{stype}</span>
            <span style="font-family:'IBM Plex Mono';font-size:16px;color:{'var(--green)' if d['net_pnl']>=0 else 'var(--red)'}">
              {'+' if d['net_pnl']>=0 else ''}${d['net_pnl']:,.2f}
            </span>
          </div>
          <div class="cat-metric"><span style="color:var(--muted)">Trades</span><strong>{d['trades']}</strong></div>
          <div class="cat-metric"><span style="color:var(--muted)">Win Rate</span><strong>{d['win_rate']:.1f}% ({d['wins']}W / {d['losses']}L)</strong></div>
          <div class="cat-metric"><span style="color:var(--muted)">Profit Factor</span><strong>{d['pf']:.2f}</strong></div>
          <div class="cat-metric"><span style="color:var(--muted)">Avg Win / Loss</span><span style="font-family:'IBM Plex Mono'">${d['avg_win']:.1f} / ${d['avg_loss']:.1f}</span></div>
        </div>
        """

    html_content += """
      </div>
    </div>

    <!-- Pipeline Runs Comparison Table -->
    <div class="panel">
      <div class="panel-head">
        <h2>Pipeline Category & Symbol Comparison</h2>
        <span style="font-size:13px;color:var(--muted)">Performance by Ticker & Mode</span>
      </div>
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Run / Category</th>
              <th>Symbol</th>
              <th>Mode</th>
              <th class="num">Trades</th>
              <th class="num">Win Rate</th>
              <th class="num">Profit Factor</th>
              <th class="num">Net PnL</th>
              <th class="num">Expectancy</th>
            </tr>
          </thead>
          <tbody>
    """

    for r in runs_data:
        pnl = r.get("net_pnl", 0.0)
        pnl_cls = "pos" if pnl >= 0 else "neg"
        html_content += f"""
            <tr>
              <td><strong>{r.get('run_name')}</strong></td>
              <td><span class="badge">{r.get('symbol')}</span></td>
              <td><span class="tag type-b">{r.get('contract_mode').upper()}</span></td>
              <td class="num">{r.get('trades')}</td>
              <td class="num">{r.get('win_rate'):.1f}%</td>
              <td class="num">{r.get('profit_factor'):.2f}</td>
              <td class="num" style="font-weight:700;color:{'var(--green)' if pnl>=0 else 'var(--red)'}">{'+' if pnl>=0 else ''}${pnl:,.2f}</td>
              <td class="num">${r.get('expectancy', 0.0):.2f}</td>
            </tr>
        """

    html_content += """
          </tbody>
        </table>
      </div>
    </div>

    <!-- Detailed Trade Log -->
    <div class="panel">
      <div class="panel-head">
        <h2>Detailed Trade Execution Log</h2>
        <span style="font-size:13px;color:var(--muted)">All Executed Trades with Scaled Trims & Runner Returns</span>
      </div>
      <div style="overflow-x:auto;max-height:500px;overflow-y:auto;">
        <table>
          <thead>
            <tr>
              <th>Date</th>
              <th>Symbol</th>
              <th>Setup Type</th>
              <th>Dir</th>
              <th class="num">Entry</th>
              <th class="num">Exit</th>
              <th class="num">Hold (m)</th>
              <th>T1 Hit</th>
              <th>Exit Reason</th>
              <th class="num">Banked Trim</th>
              <th class="num">Runner PnL</th>
              <th class="num">Total Net PnL</th>
              <th class="num">R-Multiple</th>
            </tr>
          </thead>
          <tbody>
    """

    for t in all_trades:
        stype = t.get("setup_type", "")
        badge_cls = "a-plus" if "A_PLUS" in stype else ("type-b" if "TYPE_B" in stype else "type-a")
        net = t.get("option_net_pnl", 0.0)
        r = t.get("r_multiple", 0.0)
        sym = t.get("symbol", "-")
        t1 = "✓ YES" if t.get("t1_hit") else "✗ NO"
        t1_color = "var(--green)" if t.get("t1_hit") else "var(--muted)"
        html_content += f"""
            <tr>
              <td>{t.get('date')}</td>
              <td><strong>{sym}</strong></td>
              <td><span class="tag {badge_cls}">{stype}</span></td>
              <td><strong>{t.get('direction')}</strong></td>
              <td class="num">${t.get('entry_price', 0.0):.2f}</td>
              <td class="num">${t.get('exit_price', 0.0):.2f}</td>
              <td class="num">{t.get('hold_minutes', 0.0):.0f}m</td>
              <td style="color:{t1_color};font-weight:700;">{t1}</td>
              <td style="font-size:12px;color:var(--muted)">{t.get('exit_reason')}</td>
              <td class="num">${t.get('banked_trim_pnl', 0.0):.2f}</td>
              <td class="num">${t.get('runner_net_pnl', 0.0):.2f}</td>
              <td class="num" style="font-weight:700;color:{'var(--green)' if net>=0 else 'var(--red)'}">{'+' if net>=0 else ''}${net:.2f}</td>
              <td class="num" style="font-weight:600;color:{'var(--green)' if r>=0 else 'var(--red)'}">{'+' if r>=0 else ''}{r:.2f}R</td>
            </tr>
        """

    html_content += """
          </tbody>
        </table>
      </div>
    </div>
  </div>
</body>
</html>
"""

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    print(f"[+] Interactive Dashboard generated successfully at: {output_path}")
    return output_path
