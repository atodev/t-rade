"""
Single-coin range experiment (PAPER ONLY): buy XRP low in its range, sell high.

While the experiment is active, main.py runs this INSTEAD of the multi-coin strategy.
It never places an order: there is no call to the exchange's order API in this path,
whatever ENABLE_LIVE or the backtest gate say.

Rules
  * Buy when price falls to BUY (it must first have been above BUY, so we never buy a bounce from below).
  * Sell at SELL. Cut the loss if price falls to STOP (checked before the target in the same candle).
  * After MAX_STOPS stop-outs the range is treated as broken: no more buys.
  * Lasts DAYS days from the first run. No new buys after that; an open trade is allowed to finish,
    then the multi-coin strategy resumes by itself.
  * Every completed 1-minute candle is processed in order, including those missed while the bot was off.

    python range_trade.py status     # where the experiment stands
    python range_trade.py end        # end it now (multi-coin resumes at the next scan)

History does NOT support range trading XRP (research_log.md, Round 7). This is an experiment.
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

SYMBOL = "XRPUSDT"
BUY, SELL, STOP = 0.905, 0.945, 0.885
DAYS = 7
MAX_STOPS = 3
START_CASH = 11.80
FEE, SLIP = 0.00075, 0.0005          # per side; slippage applies to the stop (a market order)

STATE_FILE = "xrp_state.json"
TRADES_FILE = "xrp_trades.csv"
TRADES_HEADER = "bought_utc,sold_utc,buy_price,sell_price,reason,return_pct,pnl_usd,cash_after,hours_held\n"


def _now():
    return datetime.now(timezone.utc)


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def new_state(now=None):
    now = now or _now()
    return {"started": now.isoformat(), "ends": (now + timedelta(days=DAYS)).isoformat(),
            "armed": False, "position": None, "cash": START_CASH, "trades": 0, "wins": 0,
            "stops": 0, "last_candle_ms": _ms(now) - 60_000, "finished": False}


def load(path=STATE_FILE):
    """Saved state, or None if the experiment has not started. A damaged file raises:
    silently restarting would forget an open position and reset the clock."""
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save(state, path=STATE_FILE):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, path)


def is_active(path=STATE_FILE):
    state = load(path)
    return state is None or not state["finished"]


def buying_allowed(state, when):
    return when < datetime.fromisoformat(state["ends"]) and state["stops"] < MAX_STOPS


def waiting_reason(state, now=None):
    now = now or _now()
    if state["stops"] >= MAX_STOPS:
        return f"{MAX_STOPS} stop-outs: range broken, no more buys"
    if now >= datetime.fromisoformat(state["ends"]):
        return "week is over"
    if not state["armed"]:
        return f"waiting for price to get back above ${BUY} before buying a dip"
    return f"waiting to buy at ${BUY}"


def on_candle(state, t_ms, o, h, l, c):
    """Apply one completed 1-minute candle. Mutates state; returns a list of event dicts."""
    events = []
    when = _utc(t_ms)
    pos = state["position"]
    bought_now = False

    if pos is None and state["armed"] and l <= BUY and buying_allowed(state, when):
        price = min(o, BUY)                      # resting limit order; a gap down fills lower
        pos = state["position"] = {"price": price, "time": when.isoformat(), "cash_in": state["cash"]}
        state["armed"] = False
        bought_now = True
        events.append({"type": "buy", "price": price, "time": when})

    if pos is not None:
        exit_price, reason = None, None
        if l <= STOP:                            # stop first: the cautious assumption
            raw = STOP if bought_now else min(o, STOP)
            if bought_now and o <= STOP:
                raw = o
            exit_price, reason = raw * (1 - SLIP), "stop"
        elif not bought_now and h >= SELL:
            exit_price, reason = max(o, SELL), "target"
        if exit_price is not None:
            ret = exit_price / pos["price"] - 1 - 2 * FEE
            pnl = pos["cash_in"] * ret
            state["cash"] = pos["cash_in"] + pnl
            state["trades"] += 1
            state["wins"] += ret > 0
            state["stops"] += reason == "stop"
            bought = datetime.fromisoformat(pos["time"])
            events.append({"type": "sell", "reason": reason, "price": exit_price, "buy_price": pos["price"],
                           "bought": bought, "time": when, "ret": ret, "pnl": pnl, "cash": state["cash"],
                           "hours": (when - bought).total_seconds() / 3600})
            state["position"] = None

    if state["position"] is None and c > BUY:
        state["armed"] = True
    state["last_candle_ms"] = t_ms
    return events


def record(event, path=TRADES_FILE):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        with open(path, "w") as f:
            f.write(TRADES_HEADER)
    with open(path, "a") as f:
        f.write(f"{event['bought']:%Y-%m-%d %H:%M},{event['time']:%Y-%m-%d %H:%M},{event['buy_price']:.4f},"
                f"{event['price']:.4f},{event['reason']},{event['ret'] * 100:.3f},{event['pnl']:.4f},"
                f"{event['cash']:.4f},{event['hours']:.1f}\n")


def step(client, state_path=STATE_FILE, trades_path=TRADES_FILE, now=None):
    """Fetch and apply all newly completed candles. Returns (state, events)."""
    now = now or _now()
    state = load(state_path)
    events = []
    if state is None:
        state = new_state(now)
        events.append({"type": "started", "ends": datetime.fromisoformat(state["ends"])})
    if state["finished"]:
        return state, events
    candles = client.get_historical_klines(SYMBOL, "1m", state["last_candle_ms"] + 60_000)
    for k in candles:
        t = int(k[0])
        if t <= state["last_candle_ms"] or t + 60_000 > _ms(now):      # seen, or still forming
            continue
        new = on_candle(state, t, *(float(x) for x in k[1:5]))
        for e in new:
            if e["type"] == "sell":
                record(e, trades_path)
        events += new
    if state["position"] is None and not buying_allowed(state, now) and now >= datetime.fromisoformat(state["ends"]):
        state["finished"] = True
        events.append({"type": "finished"})
    save(state, state_path)
    return state, events


def summary(state):
    lines = [f"XRP range experiment (paper): buy ${BUY} / sell ${SELL} / stop ${STOP}"]
    if state is None:
        return lines[0] + " — not started"
    ends = datetime.fromisoformat(state["ends"])
    lines.append(f"{'FINISHED' if state['finished'] else 'running'} | ends {ends:%d %b %H:%M} UTC")
    change = (state["cash"] / START_CASH - 1) * 100
    lines.append(f"closed trades {state['trades']} ({state['wins']} wins, {state['stops']} stop-outs) | "
                 f"paper cash ${state['cash']:.2f} ({change:+.1f}%)")
    if state["position"]:
        lines.append(f"holding: bought at ${state['position']['price']:.4f} (not counted in cash change)")
    elif not state["finished"]:
        lines.append(waiting_reason(state))
    return "\n".join(lines)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    st = load()
    if cmd == "end":
        st = st or new_state()
        st["ends"] = _now().isoformat()
        if st["position"] is None:
            st["finished"] = True
        else:
            print("A paper trade is open: no new buys; it finishes at the target or stop.")
        save(st)
    print(summary(st))
