"""
Backtest replica of what main.py actually runs. autotest.py uses it to judge "baseline".

    python live_sim.py                 # judge every AI-engine parameter set over the last 30 days
    python live_sim.py --calibrate     # compare with the bot's own logged sim trades (trades.csv)

Settings (stops, blacklist rules, blue-chip list...) are READ FROM main.py, and the parameter sets
from ai_engine.py, so changing them there changes the test. The LOGIC below is a copy: if strategy()
in main.py changes, change this file too.

Copied: top-gainer candidates, entry filters (on the ~30-candle frame main.py really has), skip of the
last losing / big-winning coin, blacklist, whitelist and blue-chip fallbacks, position sizing that
skips coins too expensive to buy, BTC-downtrend and Fear & Greed blocks (live entries), initial stop,
sticky danger-zone stop, target ratchet, 4000-poll time limit, one position at a time.

Not copied / approximated:
  * The "stalling, switch coin" exit: in main.py it needs price both within 0.15% of entry and at
    least 0.15% above it, so it never sells.
  * One decision per closed 1-minute candle (the bot polls a forming candle every 2-30 s).
  * Entry at the next candle's open + slippage; stops checked on the candle low and filled halfway
    between the stop and the candle close (fitted to the bot's own log).
  * Universe: each day's 20 biggest movers with enough volume (refreshed daily) plus the blue-chips.
    Pairs delisted since are missing, so results lean optimistic.
"""
import argparse
import ast
import json
import os
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

import backtest
from ai_engine import PARAM_GRID
from risk import RiskManager

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(backtest.DATA_DIR, "live")
TOP_PER_DAY = 20               # twice CANDIDATE_COUNT: a rolling 24h ranking differs from a calendar day
UNIVERSE_MAX_AGE_H = 23
DOWNLOAD_THREADS = 8
REQUESTS_PER_S = 25            # 2 weight each = 3000/min of Binance's 6000
MAX_MISSING = 0.05             # share of coins that may fail to download
CHUNK = 50                     # coins processed at once, to keep memory low on a Pi
FEE, SLIP = 0.00075, 0.0005
EQUITY = 11.80                 # account size used to decide which coins can be bought
MIN_FG = 25                    # local variable inside strategy()
LOOKBACK_MIN = 30              # getminutedata(..., "1m", "30")


def _main_constants():
    """Top-level literal assignments in main.py (importing it would start databases and clients)."""
    with open(os.path.join(HERE, "main.py")) as f:
        tree = ast.parse(f.read())
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                out[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    return out


C = _main_constants()


# ── Data ──────────────────────────────────────────────────────────────────────
def movers(daily, top=TOP_PER_DAY):
    """Coins that were among a day's `top` biggest intraday gainers with enough volume to qualify.
    `daily`: {symbol: [(day, previous close, high, quote volume), ...]}"""
    by_day = {}
    for sym, rows in daily.items():
        for day, prev_close, high, quote in rows:
            if prev_close > 0 and quote >= C.get("VOL_MIN", 5_000_000):
                by_day.setdefault(day, []).append((high / prev_close - 1, sym))
    return sorted({sym for gains in by_day.values() for _, sym in sorted(gains, reverse=True)[:top]})


def universe(client, days):
    """The bot picks from the day's top gainers, mostly small coins, so take each day's biggest movers
    over the window (plus the blue-chips). Refreshed daily; pairs no longer listed are missed."""
    path = os.path.join(backtest.DATA_DIR, f"universe_live_{days}d.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < UNIVERSE_MAX_AGE_H * 3600:
        with open(path) as f:
            return json.load(f)
    symbols = [s["symbol"] for s in client.get_exchange_info()["symbols"]
               if s["quoteAsset"] == "USDT" and s["baseAsset"] not in backtest.STABLE_BASES
               and s["symbol"].isascii() and not ("UP" in s["symbol"] or "DOWN" in s["symbol"])]

    def daily(sym):
        k = client.get_klines(symbol=sym, interval="1d", limit=days + 2)
        return sym, [(int(b[0]), float(a[4]), float(b[2]), float(b[7])) for a, b in zip(k, k[1:])]

    with ThreadPoolExecutor(DOWNLOAD_THREADS) as pool:
        found = movers(dict(pool.map(daily, symbols)))
    out = sorted(set(found) | set(C["BLUECHIP_WHITELIST"]))
    os.makedirs(backtest.DATA_DIR, exist_ok=True)
    with open(path, "w") as f:
        json.dump(out, f)
    return out


_pace_lock, _pace_next = threading.Lock(), [0.0]


def _paced():
    """At most REQUESTS_PER_S across all threads: about half Binance's per-IP allowance, which the
    running bot may share."""
    with _pace_lock:
        wait = _pace_next[0] - time.monotonic()
        _pace_next[0] = max(_pace_next[0], time.monotonic()) + 1 / REQUESTS_PER_S
    if wait > 0:
        time.sleep(wait)


def fetch_klines(client, symbol, start_ms):
    rows = []
    while True:
        for attempt in range(3):
            _paced()
            try:
                page = client.get_klines(symbol=symbol, interval="1m", startTime=start_ms, limit=1000)
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
        rows += page
        if len(page) < 1000:
            return rows
        start_ms = page[-1][0] + 60_000


def load_1m(client, symbol, days):
    """Cached 1m candles, topped up with only what is new (a full download is slow on a Pi)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{symbol}_1m.pkl")
    now = pd.Timestamp.now("UTC").tz_localize(None)
    start = now - pd.Timedelta(days=days)
    old = None
    if os.path.exists(path):
        old = pd.read_pickle(path)
        if len(old) == 0 or old.index[0] > start + pd.Timedelta(hours=1):
            old = None                                   # not enough history: fetch it all
    since = start if old is None else old.index[-1]
    k = fetch_klines(client, symbol, int(since.tz_localize("UTC").timestamp() * 1000))
    new = pd.DataFrame([row[:6] for row in k], columns=["Time", "Open", "High", "Low", "Close", "Volume"])
    new["Time"] = pd.to_datetime(new["Time"], unit="ms")
    new = new.set_index("Time").astype("float32")
    new = new[new.index + pd.Timedelta(minutes=1) <= now]        # closed candles only
    df = new if old is None else pd.concat([old, new])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index >= start]
    df.to_pickle(path + ".tmp", compression=None)
    os.replace(path + ".tmp", path)                       # a killed run must not leave half a file
    return df


def fear_greed_history(days):
    req = urllib.request.Request(f"https://api.alternative.me/fng/?limit={days + 3}",
                                 headers={"User-Agent": "t-rade/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        rows = json.load(r)["data"]
    return {pd.Timestamp(int(x["timestamp"]), unit="s").date(): int(x["value"]) for x in rows}


def make_panel(frames):
    """{symbol: 1m frame} -> arrays on one shared minute index, plus the bot's candidate ranking.
    Built in float32 and in batches: several hundred coins must fit on a Raspberry Pi.
    Empties `frames` as it goes to free memory."""
    syms = list(frames)
    idx = frames["BTCUSDT"].index
    keys = ["Open", "High", "Low", "Close", "Volume"]
    P = {k: np.full((len(idx), len(syms)), np.nan, "float32") for k in keys}
    for i, s in enumerate(syms):
        df = frames.pop(s).reindex(idx)
        for k in keys:
            P[k][:, i] = df[k].values
    named = np.array([not ("UP" in s or "DOWN" in s) for s in syms])   # same crude rule as top_symbols()
    eligible = np.full(P["Close"].shape, np.nan, "float32")
    for a in range(0, len(syms), CHUNK):
        close = pd.DataFrame(P["Close"][:, a:a + CHUNK].astype("float64"))
        volume = pd.DataFrame(P["Volume"][:, a:a + CHUNK].astype("float64"))
        quote24 = (close * volume).rolling(1440, min_periods=1440).sum()
        change24 = close / close.shift(1440) - 1
        eligible[:, a:a + CHUNK] = change24.where((quote24 >= C.get("VOL_MIN", 5_000_000)) & named[a:a + CHUNK])
    rank = np.full(eligible.shape, np.nan, "float32")
    for a in range(0, len(idx), 5000):
        rank[a:a + 5000] = pd.DataFrame(eligible[a:a + 5000]).rank(axis=1, ascending=False, method="first")
    return dict(idx=idx, syms=syms, rank=rank, **P)


def load_panel(days=30, client=None):
    from binance.client import Client
    client = client or Client("", "")

    def get(sym):
        try:
            return sym, load_1m(client, sym, days + 1)                 # +1 day to warm up the ranking
        except Exception as e:
            if sym == "BTCUSDT":
                raise
            print(f"  skip {sym}: {e}", file=sys.stderr)
            return sym, None

    with ThreadPoolExecutor(DOWNLOAD_THREADS) as pool:
        results = list(pool.map(get, universe(client, days)))
    missing = [sym for sym, df in results if df is None]
    if len(missing) > MAX_MISSING * len(results):          # don't judge on a patchy universe
        raise RuntimeError(f"price download failed for {len(missing)} of {len(results)} coins")
    return make_panel({sym: df for sym, df in results if df is not None})


# ── Entry rules ───────────────────────────────────────────────────────────────
def entry_matrix(P, target, fast, slow):
    """True where a coin passes main.py's entry filters on that closed candle."""
    out = np.zeros(P["Close"].shape, bool)
    n = LOOKBACK_MIN - slow                      # rows left after getminutedata drops the first `slow`
    if n < 6:                                    # "widening" can then never be true: no trades
        return out
    for a in range(0, out.shape[1], CHUNK):
        out[:, a:a + CHUNK] = _entry_chunk(P["Close"][:, a:a + CHUNK], P["Volume"][:, a:a + CHUNK],
                                           target, fast, slow, n)
    return out


def _entry_chunk(close_values, volume_values, target, fast, slow, n):
    close = pd.DataFrame(close_values.astype("float64"))
    vol = pd.DataFrame(volume_values.astype("float64"))
    diff = close.rolling(fast).mean() - close.rolling(slow).mean()
    split = diff / close * 100
    momentum = close > close.shift(n - 1)
    vsd = vol.rolling(n).std()
    vol_risk = (((vol - vol.rolling(n).mean()) / vsd).clip(lower=0) * 2).where(vsd > 0, 0.0)
    risk = ((split.abs() * 10 + vol_risk) / 2).clip(upper=10)
    rising = ((close > close.shift(1)).astype(int) + (close.shift(1) > close.shift(2)).astype(int)
              + (close.shift(2) > close.shift(3)).astype(int)) >= 2
    ok = ((diff > 0) & momentum & (split >= (target - 1) * 100 * 0.20) & (diff > diff.shift(5))
          & ~((risk < 2) | ((risk >= 6) & (risk < 8))) & rising)
    return ok.values


def market_ok(P, fear_greed):
    """Per candle: would main.py allow a LIVE entry? (BTC not in a 5m downtrend and F&G >= 25)."""
    idx = P["idx"]
    btc = pd.Series(P["Close"][:, P["syms"].index("BTCUSDT")], index=idx)
    five = btc.resample("5min", label="right", closed="right").last().dropna()
    spread = (five.rolling(9).mean() - five.rolling(21).mean()) / five * 100
    down = (spread < 0) & (spread < spread.shift(5))
    down = down.reindex(idx + pd.Timedelta(minutes=1), method="ffill").fillna(False).values.astype(bool)
    ok = ~down
    if fear_greed is not None:
        fg = np.array([fear_greed.get(d, 100) for d in idx.date])
        ok &= fg >= MIN_FG
    return ok


# ── Simulation ────────────────────────────────────────────────────────────────
def exit_trade(o, h, l, c, j, entry, sl, target, fee, max_polls=4000):
    """Returns (exit_bar, raw_exit_price, reason) using main.py's in-trade rules."""
    base, stop_frac, adj = entry, sl, 0
    n, k, last = len(c), j, j
    while k < n and k - j < max_polls:
        if c[k] == c[k]:                                    # skip gaps in the data
            last = k
            if l[k] <= base * stop_frac:
                level = base * stop_frac
                return k, (min(level, o[k]) if k > j else level), "stop"
            price = c[k]
            if price > base * target:
                adj += 1
                base = price
                stop_frac = max(0.9915, entry * (1 + 2 * C["BNB_FEE_RATE"]) / base) if adj == 1 else 0.99
            if price < entry and adj == 0 and C["DANGER_ZONE_SL"] > stop_frac:
                stop_frac = C["DANGER_ZONE_SL"]
        k += 1
    return last, c[last], "time"


def simulate(P, sl, target, fast, slow, allowed=None, fee=FEE, slip=SLIP, start=0):
    """Run the bot's rules over the panel. Returns a DataFrame of trades (ret is net of costs)."""
    passes = entry_matrix(P, target, fast, slow)
    idx, syms, rank, close = P["idx"], P["syms"], P["rank"], P["Close"]
    col = {s: i for i, s in enumerate(syms)}
    blue = [col[s] for s in C["BLUECHIP_WHITELIST"] if s in col]
    blue_set = set(blue)
    sizer = RiskManager(os.path.join(HERE, ".live_sim_sizing_unused.json"))
    sized = {}

    def size(t, s):
        price = close[t, s]
        if (t, s) not in sized:
            sized[(t, s)] = sizer.size(EQUITY, float(price), 1.0 - sl)[0]
        return sized[(t, s)]

    gate = passes.any(axis=1)
    if allowed is not None:
        gate &= allowed
    bars = np.flatnonzero(gate[start:len(idx) - 2]) + start

    minutes = idx.values.astype("datetime64[m]").astype(np.int64)
    black, white, recent = {}, {}, {}          # coin -> expiry; coin -> [(minute, won)]
    last_coin, free, trades, i = None, start, [], 0
    while i < len(bars):
        t = bars[i]
        if t < free:
            i = np.searchsorted(bars, free)
            continue
        now = minutes[t]
        black = {s: e for s, e in black.items() if e > now}
        white = {s: e for s, e in white.items() if e > now}
        passing = np.flatnonzero(passes[t])
        top = sorted((s for s in passing if rank[t, s] <= C.get("CANDIDATE_COUNT", 10)), key=lambda s: rank[t, s])
        ok = set(passing)
        choices = ([s for s in top if s != last_coin and s not in black]
                   + [s for s in white if s in ok]
                   + [s for s in blue if s in ok and s not in black])
        pick = next(((s, q) for s in choices for q in [size(t, s)] if q), None)
        i += 1
        if pick is None:
            continue
        s, qty = pick
        j = t + 1
        entry = P["Open"][j, s] * (1 + slip)
        if entry != entry:
            continue
        k, raw, reason = exit_trade(P["Open"][:, s], P["High"][:, s], P["Low"][:, s], close[:, s],
                                    j, entry, sl, target, fee)
        if reason == "stop":
            # The bot sells at the price it sees at its next poll, past the stop. Halfway between the stop
            # and the candle close matched its own log (Nov-Dec 2026: stop price -0.15%/trade, close -0.39%,
            # bot -0.25%). A fitted figure: recheck with --calibrate.
            raw = (raw + min(raw, float(close[k, s]))) / 2
        exit_price = raw * (1 - slip)
        ret = exit_price / entry - 1 - fee * (1 + exit_price / entry)
        trades.append(dict(symbol=syms[s], entry_time=idx[j], exit_time=idx[k], ret=ret, reason=reason))

        # bookkeeping done by main.py after a sell
        now = minutes[k]
        won = exit_price >= entry                      # main.py compares prices, not net P&L
        if not won:
            last_coin = s
        elif ret * qty * entry >= C["SIGNIFICANT_WIN_PNL"]:
            last_coin = s
        else:
            last_coin = None
        history = [(m, w) for m, w in recent.get(s, []) if m >= now - C["BLACKLIST_WINDOW_HOURS"] * 60]
        history.append((now, won))
        recent[s] = history
        losses = sum(not w for _, w in history)
        wins = sum(w for _, w in history)
        if losses >= C["BLACKLIST_LOSSES_TRIGGER"] and s not in blue_set:
            black[s] = now + C["BLACKLIST_DURATION_HOURS"] * 60
            white.pop(s, None)
        elif wins >= C["WHITELIST_WINS_TRIGGER"]:
            white[s] = now + C["WHITELIST_DURATION_HOURS"] * 60
            black.pop(s, None)
        free = k + 1
    return pd.DataFrame(trades, columns=["symbol", "entry_time", "exit_time", "ret", "reason"])


def parameter_sets():
    """Every (SL, Target, fast, slow) the bot can be running: the AI engine cycles through these."""
    start = (C["current_sl"], C["current_target"], C["current_ma_fast"], C["current_ma_slow"])
    return list(dict.fromkeys([start] + [tuple(p) for p in PARAM_GRID]))


def run_all(days=30, client=None):
    """({parameter set: trades} for a LIVE bot over the last `days` days, share of time buys were allowed)."""
    P = load_panel(days, client)
    allowed = market_ok(P, fear_greed_history(days))
    start = min(1440, len(P["idx"]) - 3)
    share = float(allowed[start:].mean())
    return {p: simulate(P, *p, allowed=allowed, start=start) for p in parameter_sets()}, share


# ── Command line ──────────────────────────────────────────────────────────────
def describe(t, days):
    if not len(t):
        return "no trades"
    return (f"n={len(t):>5}  {len(t) / days:5.1f}/day  win {(t.ret > 0).mean():5.1%}  "
            f"avg {t.ret.mean() * 100:+.3f}%/trade")


def calibrate(days):
    """Same rules and costs as the Pi's paper fills (no slippage, no live-only market blocks)."""
    log = []
    with open(os.path.join(HERE, "trades.csv")) as f:
        for line in f:
            p = line.strip().split(",")
            try:
                if len(p) > 24 and p[4] == "sell" and p[5] == "sim" and float(p[7]) > 0 and float(p[8]) > 0:
                    log.append((pd.Timestamp(p[0]), float(p[9]) / float(p[8]), int(p[23]), int(p[24])))
            except ValueError:
                continue
    log = pd.DataFrame(log, columns=["time", "ret", "fast", "slow"])
    # trades.csv holds the bot's LOCAL time (getminutedata shifts candles); assumes this machine shares its timezone
    log["time"] -= pd.Timedelta(seconds=time.localtime().tm_gmtoff)
    P = load_panel(days)
    start_time = P["idx"][min(1440, len(P["idx"]) - 3)]
    seen = log[(log.time >= start_time) & (log.time <= P["idx"][-1])]
    print(f"\ncompared window: {start_time:%d %b %H:%M} → {P['idx'][-1]:%d %b %H:%M} UTC")
    if not len(seen):
        print("no logged sim trades in this window")
        return
    print("bot's own sim log:      ", describe(seen, (P['idx'][-1] - start_time).days or 1))
    print("  MA pairs it used:", seen.groupby(["fast", "slow"]).size().to_dict())
    for p in parameter_sets():
        t = simulate(P, *p, slip=0.0, start=min(1440, len(P["idx"]) - 3))
        print(f"replica SL={p[0]} TP={p[1]} MA({p[2]}/{p[3]}): ".ljust(38), describe(t, (P['idx'][-1] - start_time).days or 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--calibrate", action="store_true")
    a = ap.parse_args()
    if a.calibrate:
        calibrate(a.days)
        return
    results, share = run_all(a.days)
    print(f"BTC and Fear & Greed rules allowed live buys {share:.0%} of the time")
    for p, t in results.items():
        print(f"SL={p[0]} TP={p[1]} MA({p[2]}/{p[3]}): ".ljust(32), describe(t, a.days))


if __name__ == "__main__":
    main()
