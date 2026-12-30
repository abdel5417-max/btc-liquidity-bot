"""First 5m rejection of the 1H / 4H liquidity boxes (same rules as the 'Vibe Zones' indicator)."""
import json, os, sys, time, urllib.parse, urllib.request, threading
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT", "HYPEUSDT", "XMRUSDT", "LINKUSDT"]
# Pivot lookback used to detect a box. The indicator's full set is (14, 42, 120); 14 and even 42
# still create boxes that form and get invalidated within a few candles during a trend — minor,
# short-lived noise. Keeping only 120 (the longest lookback) matches what you see on the real
# chart: a handful of major, persistent zones, not dozens of small ones.
PIVOT_WINDOWS = (120,)
PER_SIDE, WIDTH = 3, 1.0          # indicator settings
BODY_OUTSIDE = True               # whole body outside the box (False: close only)
MAX_LATE = 30 * 60_000            # do not send signals older than 30 minutes
STATE = "zones_state.json"
MS = {"5m": 300_000, "1h": 3_600_000, "4h": 14_400_000}

MAX_WORKERS = len(SYMBOLS)         # every symbol checked fully in parallel (only 7 of them)
MIN_REQUEST_GAP = 0.05              # seconds between ANY two HTTP requests, across all threads combined (~20 req/s)
_rate_lock = threading.Lock()
_last_call = [0.0]

def get(url):
    with _rate_lock:                                  # global throttle: safe even with several threads hitting
        wait = _last_call[0] + MIN_REQUEST_GAP - time.time()  # the API at once, since no two requests ever fire closer
        if wait > 0:                                   # than MIN_REQUEST_GAP apart, regardless of which thread sends them
            time.sleep(wait)
        _last_call[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.load(res)

def send(text):
    token = os.environ.get("BOT_TOKEN") or os.environ["TELEGRAM_TOKEN"]
    q = urllib.parse.urlencode({"chat_id": os.environ["CHAT_ID"], "text": text})
    get(f"https://api.telegram.org/bot{token}/sendMessage?{q}")

def candles(symbol, interval, pages):
    base = f"https://fapi.bitunix.com/api/v1/futures/market/kline?symbol={symbol}&interval={interval}&limit=200"
    rows, end = {}, ""
    for _ in range(pages):
        body = get(base + end)
        if not body.get("data"):
            break
        for d in body["data"]:
            t = int(float(d["time"]))
            rows[t] = dict(time=t, o=float(d["open"]), h=float(d["high"]), l=float(d["low"]), c=float(d["close"]))
        end = f"&endTime={min(rows)}"
    now = time.time() * 1000
    return [rows[t] for t in sorted(rows) if t + MS[interval] <= now]    # closed only

def levels(k, ms):
    """Every level with the time it appeared and was removed, plus box height per candle."""
    out, cells = [], []
    highs, lows = [c["h"] for c in k], [c["l"] for c in k]
    for i, c in enumerate(k):
        full = i >= 776
        cells.append((max(highs[i-776:i+1]) - min(lows[i-776:i+1])) / 200 if full else c["c"] * 0.001)
    for side, vals, pick, field in ((1, highs, max, "h"), (-1, lows, min, "l")):
        series = [[pick(vals[max(0, i-n+1):i+1]) for i in range(len(k))] for n in PIVOT_WINDOWS]
        alive = []
        for i, c in enumerate(k):
            end = c["time"] + ms
            half = cells[i] * WIDTH / 2
            for lv in alive[:]:
                edge = lv["price"] - side * half                      # same "near edge" used for the rejection signal
                # Invalidate when the candle's BODY closes inside the box or breaks all the way
                # through it (close at/beyond the near edge) — a wick alone never kills a box.
                if side * (c["c"] - edge) >= 0 or i - lv["i"] > 1000:
                    lv["died"] = end
                    alive.remove(lv)
            for n, s in zip(PIVOT_WINDOWS, series):
                if i >= n + 2 and side * (s[i] - s[i-3]) > 0 and s[i] == s[i-1]:
                    same = [x for x in alive if abs(x["price"] - s[i]) <= s[i] * 4e-6]
                    if same:
                        same[0]["i"] = i
                    else:
                        lv = dict(side=side, price=s[i], born=end, i=i, died=None)
                        alive.append(lv)
                        out.append(lv)
    return out, [(c["time"] + ms, cell) for c, cell in zip(k, cells)]

def first_rejections(m5, htf):
    """htf: list of (name, ms, levels, cells). Returns {zone key: (candle, name, side, price)}."""
    first = {}
    for idx, c in enumerate(m5):
        t = c["time"]
        for name, ms, lvs, cells in htf:
            closed = [cell for end, cell in cells if end <= t]
            if not closed:
                continue
            half = closed[-1] * WIDTH / 2
            start = t - t % ms                       # still open 1H / 4H candle
            forming = []
            j = idx - 1
            while j >= 0 and m5[j]["time"] >= start:
                forming.append(m5[j])
                j -= 1
            for side, wick, pick in ((1, "h", max), (-1, "l", min)):
                extreme = pick((x[wick] for x in forming), default=None)
                shown = [v["price"] for v in lvs
                         if v["side"] == side and v["born"] <= t and (v["died"] is None or v["died"] > t)
                         and (extreme is None or side * (v["price"] - extreme) > 0)]
                for price in sorted(shown, key=lambda p: side * p)[:PER_SIDE]:
                    edge = price - side * half
                    body = c["c"] if not BODY_OUTSIDE else (max if side == 1 else min)(c["o"], c["c"])
                    if side * (c[wick] - edge) >= 0 and side * (body - edge) < 0:
                        first.setdefault(f"{name}-{side}-{price}", (c, name, side, price))
    return first

def check(symbol, sent, now):
    m5 = candles(symbol, "5m", 2)
    htf = []
    for name, interval in (("1H", "1h"), ("4H", "4h")):
        lvs, cells = levels(candles(symbol, interval, 6), MS[interval])
        htf.append((name, MS[interval], lvs, cells))
    groups = {}
    for key, (c, name, side, price) in first_rejections(m5, htf).items():
        key = f"{symbol}-{key}"
        if key in sent:
            continue
        sent.append(key)                             # one alert per box
        if now - (c["time"] + MS["5m"]) <= MAX_LATE:
            groups.setdefault((c["time"], side), (c, []))[1].append(f"{name}: {price:.8g}")
    for (t, side), (c, zones) in sorted(groups.items()):
        when = datetime.fromtimestamp((t + MS["5m"]) / 1000, timezone(timedelta(hours=3, minutes=30)))
        title = "🔴 Bearish" if side == 1 else "🟢 Bullish"
        send(f"{title} | {symbol} | 5m\nنقدینگی {' ، '.join(zones)}\nقیمت: {c['c']:.8g}\n{when:%m-%d %H:%M}")

def run(sent):
    now = time.time() * 1000                          # one shared reference point for this whole run
    failed = 0
    # Keys are "{symbol}-{name}-{side}-{price}", unique per symbol, so threads never
    # touch the same key in `sent` at once — safe to share the list without a lock.
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(check, symbol, sent, now): symbol for symbol in SYMBOLS}
        for fut in as_completed(futures):
            symbol = futures[fut]
            try:
                fut.result()
            except Exception as e:                    # one coin must not stop the others
                failed += 1
                print(symbol, "error:", type(e).__name__, getattr(e, "code", ""))
    del sent[:-2000]
    with open(STATE, "w") as f:
        json.dump(sent, f)
    if failed == len(SYMBOLS):
        raise SystemExit("all symbols failed")

def main():
    sent = json.load(open(STATE)) if os.path.exists(STATE) else []
    if os.environ.get("TEST") == "true":
        send("✅ ربات باکس‌های نقدینگی وصل شد")
    if "loop" not in sys.argv:
        return run(sent)
    while True:                                      # own computer
        run(sent)
        time.sleep(300 - time.time() % 300 + 3)      # just after each 5m close

if __name__ == "__main__":
    main()
