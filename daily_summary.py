"""
daily_summary.py — 8am daily executive summary sent to Telegram.

Measures:
  - AI engine performance (param cycles, best params, eval trend)
  - t-rade vs market (BTC % move vs portfolio % move since session start)
  - Equity trajectory (actual vs required curve to hit target)
  - Objective status (days elapsed, days remaining, gap to target)
  - Session stats (total trades, win rate, avg P&L, best/worst tokens)
  - Risk profile (dominant risk band, avg hold time)
  - Warnings

Run via crontab (8am NZST = 7pm UTC previous day, adjust for your tz):
  0 20 * * * cd /home/tombutler/t-rade && python daily_summary.py >> /tmp/daily_summary.out 2>&1
"""

import urllib.request
import urllib.parse
import io
import json
import re
import os
import csv
from datetime import datetime, timedelta
from dotenv import load_dotenv
from risk import live_enabled_by_user
import range_trade

load_dotenv()
TELEGRAM_TOKEN  = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT   = os.getenv("TELEGRAM_CHAT_ID")

# Mission 3 (reset 2026-11-23). Goal: recover the original $19.19 stake in 90 days (~0.5%/day),
# gated by process milestones. The earlier 10x-in-10-days target had no supported edge behind it.
START_EQUITY    = 11.80                   # equity at the reset (last real balance)
TARGET_EQUITY   = 19.19
START_DATE      = datetime(2026, 11, 23)
TOTAL_DAYS      = 90
EQUITY_LADDER   = [1.05, 1.15, 1.30, TARGET_EQUITY / START_EQUITY]   # multiples of START_EQUITY

# Process milestones (sim counts, live gated by autotest.py)
MIN_TRADES      = 150      # completed trades since reset before judging anything
MIN_WIN_RATE    = 45.0     # % — break-even is ~44% at current costs
LIVE_TRADES_REQ = 30       # profitable live trades required, at small size
MAX_DRAWDOWN    = 10.0     # % of equity

# ── Helpers ───────────────────────────────────────────────────────────────────

def send_text(msg):
    data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT, "text": msg}).encode()
    req  = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", data=data
    )
    urllib.request.urlopen(req, timeout=10)

def send_photo(img_bytes, caption=""):
    boundary = b"----DailySummaryBoundary"
    def part(name, value, filename=None, content_type=None):
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename:
            disp += f'; filename="{filename}"'
        header = f"--{boundary.decode()}\r\n{disp}\r\n"
        if content_type:
            header += f"Content-Type: {content_type}\r\n"
        return header.encode() + b"\r\n" + (value if isinstance(value, bytes) else value.encode()) + b"\r\n"
    body = (
        part("chat_id", TELEGRAM_CHAT) +
        part("caption", caption) +
        part("photo", img_bytes, filename="equity.png", content_type="image/png") +
        f"--{boundary.decode()}--\r\n".encode()
    )
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"}
    )
    urllib.request.urlopen(req, timeout=15)

def read_file(path):
    try:
        with open(path) as f:
            return f.readlines()
    except FileNotFoundError:
        return []

def fetch_json(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "t-rade/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read())
    except Exception:
        return None

# ── Data collection ───────────────────────────────────────────────────────────

def load_trades():
    """Return list of sell rows as dicts."""
    rows = []
    try:
        with open("trades.csv") as fh:
            for line in fh:
                parts = line.strip().split(",")
                if len(parts) < 17 or parts[4] != "sell":
                    continue
                try:
                    ts  = datetime.strptime(parts[0][:19], "%Y-%m-%d %H:%M:%S")
                    if float(parts[7] or 0) <= 0:      # zero-quantity phantom rows are not trades
                        continue
                    pnl = float(parts[9]) if parts[9] else 0.0
                    bal = float(parts[17]) if len(parts) > 17 else 0.0
                    rows.append({
                        "ts":    ts,
                        "asset": parts[3],
                        "ind":   parts[16],   # p or l
                        "mode":  parts[5],    # live or sim
                        "pnl":   pnl,
                        "bal":   bal,
                        "risk":  float(parts[22]) if len(parts) > 22 else 0.0,
                        "hold":  float(parts[25]) if len(parts) > 25 else 0.0,
                    })
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return rows

def parse_strategy_log():
    lines = read_file("strategy_log.md")
    result = {"sl": "?", "target": "?", "ma": "?", "wr": "?",
              "avg_pnl": "?", "proj": "?", "cycle": "0", "status": "?",
              "best_params": "?", "param_switches": 0}
    switches = 0
    for line in lines:
        m = re.search(r"SL=([\d.]+).*?Target=([\d.]+)", line)
        if m:
            result["sl"] = m.group(1)
            result["target"] = m.group(2)
        m = re.search(r"MA\((\d+)/(\d+)\)", line)
        if m:
            result["ma"] = f"{m.group(1)}/{m.group(2)}"
        m = re.search(r"Win Rate.*?([\d.]+)%.*?\((\d+)W / (\d+)L\)", line)
        if m:
            result["wr"] = f"{m.group(1)}% ({m.group(2)}W/{m.group(3)}L)"
        m = re.search(r"Avg PnL.*?\$([-\d.]+)", line)
        if m:
            result["avg_pnl"] = f"${m.group(1)}"
        m = re.search(r"Projected 7d Equity.*?\$([-\d.]+)", line)
        if m:
            result["proj"] = f"${m.group(1)}"
        m = re.search(r"Status.*?(on.track|below target)", line)
        if m:
            result["status"] = m.group(1)
        m = re.search(r"Cycle-(\d+)", line)
        if m:
            result["cycle"] = m.group(1)
        if "Switching to param set" in line:
            switches += 1
    result["param_switches"] = switches
    return result

def trade_breakdown(trades):
    """Best/worst token, hour, risk band and hold band for the trades passed in (this mission only).
    analytics_report.md covers all trades ever, so it must not be used in the summary."""
    def averages(key, min_n):
        groups = {}
        for t in trades:
            k = key(t)
            if k is not None:
                groups.setdefault(k, []).append(t["pnl"])
        return {k: (sum(v) / len(v), len(v)) for k, v in groups.items() if len(v) >= min_n}

    def band(value, edges, labels):
        for edge, label in zip(edges, labels):
            if value <= edge:
                return label
        return labels[-1]

    def pick(groups, fn, fmt):
        if not groups:
            return "not enough trades yet"
        k = fn(groups, key=lambda g: groups[g][0])
        return fmt.format(k=k, avg=groups[k][0], n=groups[k][1])

    tokens = averages(lambda t: t["asset"], 3)
    hours  = averages(lambda t: t["ts"].hour, 3)
    risks  = averages(lambda t: band(t["risk"], [2, 4, 6, 8], ["0–2", "2–4", "4–6", "6–8", "8–10"]), 3)
    holds  = averages(lambda t: band(t["hold"] / 60, [5, 15, 30, 60],
                      ["<5m", "5–15m", "15–30m", "30–60m", ">60m"]) if t["hold"] > 0 else None, 3)
    token_fmt = "{k} (${avg:+.4f}/trade, {n} trades)"
    band_fmt  = "{k} (avg ${avg:+.4f}, {n} trades)"
    return {
        "best_token":  pick(tokens, max, token_fmt),
        "worst_token": pick(tokens, min, token_fmt),
        "best_hour":   pick(hours, max, "{k:02d}:00 UTC (avg ${avg:+.4f}, {n} trades)"),
        "best_risk":   pick(risks, max, band_fmt),
        "best_hold":   pick(holds, max, band_fmt),
    }

def get_btc_24h():
    """Return BTC 24h price change %."""
    data = fetch_json("https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT")
    if data:
        try:
            return float(data["priceChangePercent"])
        except Exception:
            pass
    return None

def get_fear_greed():
    data = fetch_json("https://api.alternative.me/fng/?limit=1")
    if data:
        try:
            e = data["data"][0]
            return int(e["value"]), e["value_classification"]
        except Exception:
            pass
    return None, "unknown"

def get_btc_dominance():
    # Try CMC first, fall back to CoinGecko (may be stale on free tier)
    data = fetch_json("https://api.coinmarketcap.com/data-api/v3/global-metrics/quotes/latest")
    if data:
        try:
            return round(data["data"]["btcDominance"], 1)
        except Exception:
            pass
    data = fetch_json("https://api.coingecko.com/api/v3/global")
    if data:
        try:
            return round(data["data"]["market_cap_percentage"]["btc"], 1)
        except Exception:
            pass
    return None

def max_drawdown_pct(trades):
    run = peak = START_EQUITY
    dd = 0.0
    for t in trades:
        run += t["pnl"]
        peak = max(peak, run)
        dd = max(dd, (peak - run) / peak * 100)
    return dd

def gate_status():
    try:
        with open("strategy_state.json") as f:
            st = json.load(f)
        return bool(st.get("live_ok")), st.get("candidate"), st.get("consecutive_passes", 0)
    except Exception:
        return False, None, 0

# ── Equity trajectory chart ───────────────────────────────────────────────────

def build_equity_chart(trades):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
        import numpy as np
    except ImportError as e:
        print(f"matplotlib not available: {e}")
        return None

    now      = datetime.now()
    elapsed  = (now - START_DATE).total_seconds() / 86400
    days_arr = np.linspace(0, TOTAL_DAYS, 200)

    # Required curve: geometric growth from START to TARGET over TOTAL_DAYS
    required = START_EQUITY * (TARGET_EQUITY / START_EQUITY) ** (days_arr / TOTAL_DAYS)

    # Actual equity from trade log
    if trades:
        run, eq_list = START_EQUITY, [START_EQUITY]
        for t in trades:
            run += t["pnl"]
            eq_list.append(run)
        ts_list  = [START_DATE] + [t["ts"] for t in trades]
    else:
        ts_list  = [START_DATE, now]
        eq_list  = [START_EQUITY, START_EQUITY]

    # Daily win rate bars (last 7 days)
    daily = {}
    for t in trades:
        day = t["ts"].date()
        if day not in daily:
            daily[day] = [0, 0]
        if t["ind"] == "p":
            daily[day][0] += 1
        else:
            daily[day][1] += 1

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9, 7), facecolor="#1a1a2e",
                                    gridspec_kw={"height_ratios": [3, 1]})

    # ── Top: equity trajectory ────────────────────────────────────────────────
    ax1.set_facecolor("#16213e")
    req_days = [START_DATE + timedelta(days=d) for d in days_arr]
    ax1.plot(req_days, required, color="#ffaa00", linewidth=1.5,
             linestyle="--", label=f"Required (→${TARGET_EQUITY:.0f})")
    ax1.plot(ts_list, eq_list, color="#00c897", linewidth=2, label="Actual equity")
    ax1.axhline(TARGET_EQUITY, color="#ff6b6b", linewidth=0.8, linestyle=":")
    for m in EQUITY_LADDER[:-1]:
        ax1.axhline(START_EQUITY * m, color="#555577", linewidth=0.6, linestyle=":")
        ax1.annotate(f" +{(m-1)*100:.0f}%", (START_DATE + timedelta(days=TOTAL_DAYS), START_EQUITY * m),
                     color="#777799", fontsize=7, va="center")
    ax1.fill_between(ts_list, eq_list, alpha=0.15, color="#00c897")

    # Mark current position
    if eq_list:
        ax1.scatter([ts_list[-1]], [eq_list[-1]], color="#00c897", s=60, zorder=5)
        ax1.annotate(f"  ${eq_list[-1]:.2f}", (ts_list[-1], eq_list[-1]),
                     color="#00c897", fontsize=9)

    ax1.set_xlim(START_DATE, START_DATE + timedelta(days=TOTAL_DAYS))
    ax1.set_ylim(min(min(eq_list), START_EQUITY) * 0.85, max(max(eq_list), TARGET_EQUITY) * 1.1)
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax1.tick_params(colors="#aaaaaa", labelsize=8)
    ax1.spines[:].set_color("#333355")
    ax1.set_ylabel("Equity ($)", color="#aaaaaa", fontsize=9)
    ax1.legend(facecolor="#1a1a2e", edgecolor="none", labelcolor="white", fontsize=8)
    ax1.set_title("t-rade Equity Trajectory", color="white", fontsize=11, fontweight="bold")

    # ── Bottom: daily W/L bars ────────────────────────────────────────────────
    ax2.set_facecolor("#16213e")
    if daily:
        days_sorted = sorted(daily.keys())
        x  = range(len(days_sorted))
        ws = [daily[d][0] for d in days_sorted]
        ls = [daily[d][1] for d in days_sorted]
        ax2.bar(x, ws, color="#00c897", label="W", edgecolor="none")
        ax2.bar(x, ls, bottom=ws, color="#e05c5c", label="L", edgecolor="none")
        ax2.set_xticks(list(x))
        ax2.set_xticklabels([d.strftime("%d %b") for d in days_sorted],
                            color="#aaaaaa", fontsize=7, rotation=20)
        ax2.tick_params(colors="#aaaaaa")
        ax2.spines[:].set_color("#333355")
        ax2.set_ylabel("Trades", color="#aaaaaa", fontsize=8)
        ax2.legend(facecolor="#1a1a2e", edgecolor="none", labelcolor="white",
                   fontsize=8, loc="upper left")
    ax2.set_title("Daily Win / Loss", color="#aaaaaa", fontsize=9)

    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=120, bbox_inches="tight",
                facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.read()

# ── Active vs inactive time ───────────────────────────────────────────────────

def compute_activity(trades, now, days=7):
    """Hours per day spent IN a trade vs NOT in a trade (scanning / waiting / stopped).
    A trade occupies [sell_time - hold_seconds, sell_time]; intervals are clipped to each day.
    The bot's own downtime can't be told apart from scanning, so it counts as inactive."""
    start_day = max(START_DATE.date(), (now - timedelta(days=days - 1)).date())
    n = (now.date() - start_day).days + 1
    if n <= 0:
        return []
    intervals = [(t["ts"] - timedelta(seconds=t["hold"]), t["ts"]) for t in trades if t["hold"] > 0]
    out = []
    for i in range(n):
        d0 = datetime.combine(start_day + timedelta(days=i), datetime.min.time())
        d1 = min(d0 + timedelta(days=1), now)
        window = max((d1 - d0).total_seconds(), 1)
        active = sum(max(0.0, (min(b, d1) - max(a, d0)).total_seconds()) for a, b in intervals)
        active = min(active, window)
        out.append({
            "day": d0.date(),
            "active": active / 3600,
            "inactive": (window - active) / 3600,
            "trades": sum(1 for t in trades if t["ts"].date() == d0.date()),
        })
    return out


def build_activity_chart(act):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as e:
        print(f"matplotlib not available: {e}")
        return None
    if not act:
        return None

    labels = [a["day"].strftime("%d %b") for a in act]
    act_h  = [a["active"] for a in act]
    ina_h  = [a["inactive"] for a in act]
    n_trades = [a["trades"] for a in act]
    tot_act, tot_ina, tot_trades = sum(act_h), sum(ina_h), sum(n_trades)

    def style(ax):
        ax.set_facecolor("#16213e")
        ax.tick_params(colors="#aaaaaa")
        ax.spines[:].set_color("#333355")

    def annotate(ax, i, a_h, i_h, n):
        tot = a_h + i_h
        pct = a_h / tot * 100 if tot else 0
        ax.text(i, tot * 1.02, f"{pct:.0f}% active\n{n} trade{'s' if n != 1 else ''}",
                ha="center", va="bottom", color="#dddddd", fontsize=7)

    fig, (ax, axt) = plt.subplots(1, 2, figsize=(10, 4.5), facecolor="#1a1a2e",
                                  gridspec_kw={"width_ratios": [len(act), 1.4]})
    # per-day bars (own scale: max 24h)
    style(ax)
    x = list(range(len(labels)))
    ax.bar(x, act_h, color="#00c897", edgecolor="none", label="In trade")
    ax.bar(x, ina_h, bottom=act_h, color="#4a5a8a", edgecolor="none", label="No trade (scanning / idle)")
    for i in x:
        annotate(ax, i, act_h[i], ina_h[i], n_trades[i])
    ax.set_xticks(x)
    ax.set_xticklabels(labels, color="#aaaaaa", fontsize=8)
    ax.set_ylabel("Hours per day", color="#aaaaaa", fontsize=9)
    ax.set_ylim(0, 24 * 1.22)
    ax.legend(facecolor="#1a1a2e", edgecolor="none", labelcolor="white", fontsize=8,
              loc="upper center", bbox_to_anchor=(0.5, -0.10), ncol=2)
    ax.set_title("Per day", color="#aaaaaa", fontsize=9)

    # total over the period (separate scale so it doesn't flatten the daily bars)
    style(axt)
    axt.bar([0], [tot_act], color="#00c897", edgecolor="none")
    axt.bar([0], [tot_ina], bottom=[tot_act], color="#4a5a8a", edgecolor="none")
    annotate(axt, 0, tot_act, tot_ina, tot_trades)
    axt.set_xticks([0])
    axt.set_xticklabels([f"TOTAL\n{len(act)} day(s)"], color="#aaaaaa", fontsize=8)
    axt.set_ylim(0, (tot_act + tot_ina) * 1.22 or 1)
    axt.set_ylabel("Hours", color="#aaaaaa", fontsize=9)
    axt.yaxis.set_label_position("right")
    axt.yaxis.tick_right()
    axt.set_title("Sum", color="#aaaaaa", fontsize=9)
    fig.suptitle("Active vs Inactive — time in a trade vs no trade", color="white", fontsize=11, fontweight="bold")

    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=120, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.read()

# ── Build and send ────────────────────────────────────────────────────────────

now     = datetime.now()
today   = now.strftime("%Y-%m-%d")
elapsed_f = max(0.0, (now - START_DATE).total_seconds() / 86400)
elapsed   = int(elapsed_f) + 1                   # "Day N"
remaining = max(0, TOTAL_DAYS - elapsed)

trades  = [t for t in load_trades() if t["ts"] >= START_DATE]   # this mission only
sl      = parse_strategy_log()
an      = trade_breakdown(trades)
btc_24h = get_btc_24h()
fg_val, fg_label = get_fear_greed()
btc_dom = get_btc_dominance()

# ── Performance metrics ───────────────────────────────────────────────────────
sells       = [t for t in trades]
last_trade  = (f"{max(t['ts'] for t in sells):%d %b %H:%M} UTC" if sells else "none since reset")
wins        = sum(1 for t in sells if t["ind"] == "p")
losses      = sum(1 for t in sells if t["ind"] == "l")
total       = wins + losses
win_rate    = wins / total * 100 if total else 0
total_pnl   = sum(t["pnl"] for t in sells)
avg_pnl     = total_pnl / total if total else 0
current_eq  = START_EQUITY + total_pnl          # real balance doesn't move in sim, so track P&L
portfolio_pct = (current_eq - START_EQUITY) / START_EQUITY * 100

# t-rade vs market
if btc_24h is not None:
    # annualise both to same timebase: daily rate
    pnl_today = sum(t["pnl"] for t in sells
                    if t["ts"].date() == now.date())
    eq_yesterday = current_eq - pnl_today
    portfolio_24h = (pnl_today / eq_yesterday * 100) if eq_yesterday else 0
    vs_market = portfolio_24h - btc_24h
    market_str = (
        f"  t-rade 24h: {portfolio_24h:+.2f}%\n"
        f"  BTC 24h:    {btc_24h:+.2f}%\n"
        f"  Alpha:      {vs_market:+.2f}%"
    )
else:
    market_str = "  Market data unavailable"

# ── Active vs inactive ────────────────────────────────────────────────────────
activity   = compute_activity(trades, now)
act_total  = sum(a["active"] for a in activity)
ina_total  = sum(a["inactive"] for a in activity)
act_pct    = act_total / (act_total + ina_total) * 100 if (act_total + ina_total) else 0
today_act  = activity[-1] if activity else None
activity_str = (
    f"  Last {len(activity)} day(s): in trade {act_total:.1f}h ({act_pct:.1f}%) | "
    f"no trade {ina_total:.1f}h ({100 - act_pct:.1f}%)\n"
    + (f"  Today: in trade {today_act['active']:.1f}h | no trade {today_act['inactive']:.1f}h | "
       f"{today_act['trades']} trade(s)" if today_act else "  No data")
)

# ── Objective status ──────────────────────────────────────────────────────────
gap         = TARGET_EQUITY - current_eq
required_now = START_EQUITY * (TARGET_EQUITY / START_EQUITY) ** (min(elapsed_f, TOTAL_DAYS) / TOTAL_DAYS)
on_curve    = current_eq >= required_now * 0.97   # 3% tolerance
daily_req   = (TARGET_EQUITY / current_eq) ** (1 / max(remaining, 1)) - 1  # % per day needed
proj_num    = float(re.sub(r"[^\d.-]", "", sl["proj"])) if sl["proj"] != "?" else 0

if on_curve:
    trajectory = f"ON CURVE (need ${required_now:.2f}, have ${current_eq:.2f})"
else:
    deficit = required_now - current_eq
    trajectory = f"BEHIND (${deficit:.2f} below required curve)"

# ── Milestones ────────────────────────────────────────────────────────────────
max_dd       = max_drawdown_pct(sells)
live_sells   = [t for t in sells if t["mode"] == "live"]
live_pnl     = sum(t["pnl"] for t in live_sells)
gate_ok, gate_cand, gate_passes = gate_status()
tick = lambda ok: "✔" if ok else "◻"
ladder_lines = "\n".join(
    f"  {tick(current_eq >= START_EQUITY * m)} +{(m - 1) * 100:.0f}%  ${START_EQUITY * m:.2f}"
    + ("  (original stake recovered)" if m == EQUITY_LADDER[-1] else "")
    for m in EQUITY_LADDER
)
p1 = total >= MIN_TRADES
p2 = p1 and win_rate >= MIN_WIN_RATE and avg_pnl > 0
p4 = len(live_sells) >= LIVE_TRADES_REQ and live_pnl > 0 and max_dd <= MAX_DRAWDOWN
process_lines = (
    f"  {tick(p1)} {MIN_TRADES} trades since reset ({total}/{MIN_TRADES})\n"
    f"  {tick(p2)} Win rate >= {MIN_WIN_RATE:.0f}% and avg P&L > 0 (now {win_rate:.0f}% / ${avg_pnl:+.4f})\n"
    f"  {tick(gate_ok)} Backtest gate approved (candidate: {gate_cand or 'none'}, passes {gate_passes}/2)\n"
    f"  {tick(p4)} {LIVE_TRADES_REQ} live trades profitable, drawdown <= {MAX_DRAWDOWN:.0f}% "
    f"(live {len(live_sells)}/{LIVE_TRADES_REQ}, ${live_pnl:+.2f}, max DD {max_dd:.1f}%)"
)

# ── AI engine summary ─────────────────────────────────────────────────────────
ai_lines = read_file("milestone_log.md")
ai_errors = sum(1 for l in ai_lines if "ERROR" in l)
ai_milestones = sum(1 for l in ai_lines if "MILESTONE" in l)
# Extract best params from milestone log (where they're actually written)
for line in ai_lines:
    m = re.search(r"New best params.*?SL=([\d.]+).*?Target=([\d.]+).*?MA\((\d+)/(\d+)\)", line)
    if m:
        sl["best_params"] = f"SL={m.group(1)} TP={m.group(2)} MA({m.group(3)}/{m.group(4)})"

# ── Warnings ──────────────────────────────────────────────────────────────────
warnings = []
if win_rate < 40 and total > 10:
    warnings.append(f"Win rate {win_rate:.0f}% below 40%")
consec_l = 0
for t in reversed(sells):
    if t["ind"] == "l":
        consec_l += 1
    else:
        break
if consec_l >= 3:
    warnings.append(f"{consec_l} consecutive losses")
if not on_curve:
    warnings.append(f"Behind required trajectory by ${required_now - current_eq:.2f}")
if max_dd > MAX_DRAWDOWN:
    warnings.append(f"Drawdown {max_dd:.1f}% exceeds {MAX_DRAWDOWN:.0f}% limit")
if ai_errors > 0:
    warnings.append(f"AI engine logged {ai_errors} error(s)")
warn_str = "\n  ".join(warnings) if warnings else "NONE"

# ── Compose message ───────────────────────────────────────────────────────────
msg = f"""📊 t-rade DAILY EXECUTIVE SUMMARY — {today}

━━━ OBJECTIVE ━━━
  Start: ${START_EQUITY:.2f}  →  Goal: ${TARGET_EQUITY:.2f} ({TARGET_EQUITY/START_EQUITY:.2f}×)
  Day {elapsed} of {TOTAL_DAYS} | {remaining} day(s) remaining
  Current equity: ${current_eq:.2f} ({portfolio_pct:+.1f}% vs start)
  Trajectory: {trajectory}
  Required daily growth: {daily_req*100:.2f}%/day from here
  Projected 7d: {sl['proj']}

━━━ MILESTONES ━━━
 Equity (sim + live P&L since reset):
{ladder_lines}
 Process:
{process_lines}

━━━ vs MARKET ━━━
{market_str}
  BTC Dominance: {f'{btc_dom}%' if btc_dom else '?'} | F&G: {fg_val} ({fg_label})

━━━ SESSION PERFORMANCE ━━━
  Latest trade: {last_trade}
  Trades: {total} ({wins}W / {losses}L — {win_rate:.1f}% WR)
  Total P&L: ${total_pnl:.4f} | Avg/trade: ${avg_pnl:.4f}
  Best token:  {an['best_token']}
  Worst token: {an['worst_token']}
  Best hour:   {an['best_hour']}
  Best risk band: {an['best_risk']}
  Best hold time: {an['best_hold']}

━━━ XRP EXPERIMENT ━━━
{range_trade.summary(range_trade.load())}

━━━ ACTIVE vs INACTIVE ━━━
{activity_str}

━━━ AI ENGINE ━━━
  Eval cycles: {sl['cycle']} | Param switches: {sl['param_switches']}
  Current params: SL={sl['sl']} TP={sl['target']} MA({sl['ma']})
  Best params found: {sl['best_params']}
  Live switch (ENABLE_LIVE): {'ON' if live_enabled_by_user() else 'OFF — sim only'}
  Engine errors: {ai_errors} | Milestones hit: {ai_milestones}

━━━ WARNINGS ━━━
  {warn_str}"""

print(msg)
send_text(msg)
print("Daily summary sent.")

try:
    chart = build_equity_chart(trades)
    if chart:
        send_photo(chart, caption=f"Equity trajectory — Day {elapsed}/{TOTAL_DAYS}")
        print("Equity chart sent.")
    else:
        print("Chart build returned None — check matplotlib install.")
except Exception as e:
    import traceback
    print(f"Chart error: {e}")
    traceback.print_exc()

try:
    act_chart = build_activity_chart(activity)
    if act_chart:
        send_photo(act_chart, caption=f"Active vs inactive — last {len(activity)} day(s)")
        print("Activity chart sent.")
except Exception as e:
    print(f"Activity chart error: {e}")
