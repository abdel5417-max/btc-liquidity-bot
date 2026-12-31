"""Vibe Zones alert bot.

Liquidity boxes of the 1H / 4H timeframes (same rules as the 'Vibe Zones' indicator)
on Bitunix LINEAR futures. The FIRST 5m candle whose wick enters / touches a box
while its body (open and close) is outside the box is candle 1. The very NEXT candle is candle 2:
if its body is also outside the box (its wick may enter) AND it closed red (upper box) or green
(lower box), the signal is sent as soon as it closes; otherwise the box is cancelled.
Standard library only. One run = one check (GitHub Actions); `python zones.py loop` for a local loop.
"""
import bisect, json, math, os, sys, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from datetime import datetime, timezone, timedelta

SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "LINKUSDT", "XMRUSDT"]
PER_SIDE, WIDTH = 3, 1.0          # indicator settings (nearest 3 boxes per side, box width)
BODY_OUTSIDE = True               # whole body outside the box (False: close only)
MAX_LATE = 30 * 60_000            # do not send signals older than 30 minutes
STATE = "zones_state.json"
MS = {"5m": 300_000, "1h": 3_600_000, "4h": 14_400_000}
TICK = {}                          # price step per symbol (Pine: syminfo.mintick)
TZ = timezone(timedelta(hours=3, minutes=30))      # Tehran


HTF = {}                           # cached 1H / 4H levels: (symbol, interval) -> (until, levels, cells)
LOCK = threading.Lock()
LAST = [0.0]


def throttle():
    """Stay under the exchange's request limit, also with several threads."""
    with LOCK:
        time.sleep(max(0.0, LAST[0] + 0.11 - time.time()))
        LAST[0] = time.time()


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.load(res)


def send(text):
    token = os.environ.get("BOT_TOKEN") or os.environ["TELEGRAM_TOKEN"]
    q = urllib.parse.urlencode({"chat_id": os.environ["CHAT_ID"], "text": text})
    get(f"https://api.telegram.org/bot{token}/sendMessage?{q}")


def tick_size(raw):
    """Smallest price step found in the data = syminfo.mintick of the chart."""
    vals = [Decimal(str(x)) for x in raw]
    if not vals:
        return 0.0
    exp = min(v.as_tuple().exponent for v in vals)
    g = 0
    for v in vals:
        g = math.gcd(g, int(v.scaleb(-exp)))
    return float(Decimal(g).scaleb(exp))


def candles(symbol, interval, pages):
    """Closed candles only, oldest first (Bitunix linear futures)."""
    base = f"https://fapi.bitunix.com/api/v1/futures/market/kline?symbol={symbol}&interval={interval}&limit=200"
    rows, end, raw = {}, "", []
    for _ in range(pages):
        throttle()
        body = get(base + end)
        if not body.get("data"):
            break
        for d in body["data"]:
            t = int(float(d["time"]))
            rows[t] = dict(time=t, o=float(d["open"]), h=float(d["high"]),
                           l=float(d["low"]), c=float(d["close"]))
            raw += [d["open"], d["high"], d["low"], d["close"]]
        end = f"&endTime={min(rows)}"
    TICK[symbol] = tick_size(raw)
    now = time.time() * 1000
    return [rows[t] for t in sorted(rows) if t + MS[interval] <= now]


def levels(k, ms, tick):
    """All liquidity levels with birth / death time, plus the box height per candle."""
    out, cells = [], []
    highs, lows = [c["h"] for c in k], [c["l"] for c in k]
    for i, c in enumerate(k):
        full = i >= 776
        cells.append((max(highs[i-776:i+1]) - min(lows[i-776:i+1])) / 200 if full else c["c"] * 0.001)
    for side, vals, pick, field in ((1, highs, max, "h"), (-1, lows, min, "l")):
        series = [[pick(vals[max(0, i-n+1):i+1]) for i in range(len(k))] for n in (14, 42, 120)]
        alive = []
        for i, c in enumerate(k):
            end = c["time"] + ms
            for lv in alive[:]:
                if side * (c[field] - lv["price"]) >= 0 or i - lv["i"] > 1000:
                    lv["died"] = end
                    alive.remove(lv)
            for n, s in zip((14, 42, 120), series):
                if i >= n + 2 and side * (s[i] - s[i-3]) > 0 and s[i] == s[i-1]:
                    # Pine f_add: a level within 2 ticks of an existing one only refreshes it
                    same = [x for x in alive if abs(x["price"] - s[i]) <= 2 * tick * (1 + 1e-6)]
                    if same:
                        for x in same:
                            x["i"] = i
                    else:
                        lv = dict(side=side, price=s[i], born=end, i=i, died=None)
                        alive.append(lv)
                        out.append(lv)
    return out, [(c["time"] + ms, cell) for c, cell in zip(k, cells)]


def first_rejections(m5, htf):
    """Returns {zone key: (candle, tf name, side, level price, box low, box high, index in m5)}."""
    first = {}
    for idx, c in enumerate(m5):
        t = c["time"]
        for name, ms, lvs, cells in htf:
            ends = [e for e, _ in cells]
            n = bisect.bisect_right(ends, t)          # HTF candles already closed at time t
            if n == 0:
                continue
            half = cells[n-1][1] * WIDTH / 2
            start = t - t % ms                        # open time of the still-forming 1H / 4H candle
            forming, j = [], idx - 1
            while j >= 0 and m5[j]["time"] >= start:
                forming.append(m5[j])
                j -= 1
            for side, wick, pick in ((1, "h", max), (-1, "l", min)):
                extreme = pick((x[wick] for x in forming), default=None)
                shown = [v["price"] for v in lvs
                         if v["side"] == side and v["born"] <= t and (v["died"] is None or v["died"] > t)
                         and (extreme is None or side * (v["price"] - extreme) > 0)]
                for price in sorted(shown, key=lambda p: side * p)[:PER_SIDE]:
                    edge = price - side * half        # box edge facing the price
                    body = c["c"] if not BODY_OUTSIDE else (max if side == 1 else min)(c["o"], c["c"])
                    if side * (c[wick] - edge) >= 0 and side * (body - edge) < 0:
                        first.setdefault(f"{name}-{side}-{price}",
                                         (c, name, side, price, price - half, price + half, idx))
    return first


def confirm(m5, idx, side, edge):
    """Looks only at the candle right after the rejection candle m5[idx]."""
    if idx + 1 >= len(m5):
        return "wait", None
    x = m5[idx + 1]
    if x["time"] != m5[idx]["time"] + MS["5m"]:
        return "cancel", None                         # gap in data
    body = x["c"] if not BODY_OUTSIDE else (max if side == 1 else min)(x["o"], x["c"])
    reversal = side * (x["c"] - x["o"]) < 0           # short: red candle, long: green candle
    return ("signal", x) if reversal and side * (body - edge) < 0 else ("cancel", None)


def htf_levels(symbol, interval, needed):
    """Levels of one higher timeframe; downloaded again only when a needed candle has closed."""
    ms = MS[interval]
    cached = HTF.get((symbol, interval))
    if not cached or cached[0] < needed // ms * ms:
        until = int(time.time() * 1000) // ms * ms
        k = candles(symbol, interval, 6)
        cached = (until, *levels(k, ms, TICK[symbol]))
        HTF[(symbol, interval)] = cached
    return cached[1], cached[2]


def check(symbol, sent, now, expect=0):
    m5 = candles(symbol, "5m", 2)
    for _ in range(10):                               # the exchange may publish the candle a bit late
        if m5 and m5[-1]["time"] >= expect:
            break
        time.sleep(0.5)
        m5 = candles(symbol, "5m", 2)
    htf = []
    for name, interval in (("1H", "1h"), ("4H", "4h")):
        # candle 1 opened two 5m candles ago: levels closed before that are enough
        lvs, cells = htf_levels(symbol, interval, int(now) - 2 * MS["5m"])
        htf.append((name, MS[interval], lvs, cells))
    groups = {}
    for key, (c, name, side, price, lo, hi, idx) in first_rejections(m5, htf).items():
        key = f"{symbol}-{key}"
        if key in sent:
            continue
        status, r = confirm(m5, idx, side, lo if side == 1 else hi)
        if status == "wait":
            continue                                  # not decided yet: check again next run
        sent.append(key)                              # one decision per box (signal or cancelled)
        if status == "signal" and now - (r["time"] + MS["5m"]) <= MAX_LATE:
            kind = "سقف (Upper)" if side == 1 else "کف (Lower)"
            line = (f"• باکس نقدینگی {name} - {kind}\n"
                    f"  سطح: {price:.8g}\n"
                    f"  محدوده باکس: {lo:.8g} تا {hi:.8g}\n"
                    f"  کندل اول: High {c['h']:.8g} | Low {c['l']:.8g} | Close {c['c']:.8g}")
            groups.setdefault((r["time"], side), (r, []))[1].append(line)
    for (t, side), (c, zones) in sorted(groups.items()):
        when = datetime.fromtimestamp((t + MS["5m"]) / 1000, TZ)
        title = "🔴 Bearish" if side == 1 else "🟢 Bullish"
        colour = "قرمز" if side == 1 else "سبز"
        send(f"{title} | {symbol} | 5m\n"
             f"کندل دوم {colour} بود و بدنه‌اش بیرون باکس بسته شد.\n\n"
             + "\n".join(zones) +
             f"\n\nکندل دوم: Open {c['o']:.8g} | High {c['h']:.8g} | Low {c['l']:.8g} | Close {c['c']:.8g}"
             f"\nزمان بسته شدن: {when:%Y-%m-%d %H:%M} (تهران)")


def run(sent, expect=0):
    def one(symbol):
        try:
            check(symbol, sent, time.time() * 1000, expect)
            return 0
        except Exception as e:                        # one coin must not stop the others
            print(symbol, "error:", type(e).__name__, getattr(e, "code", ""))
            return 1
    with ThreadPoolExecutor(max_workers=len(SYMBOLS)) as pool:
        failed = sum(pool.map(one, SYMBOLS))
    del sent[:-2000]
    with open(STATE, "w") as f:
        json.dump(sent, f)
    if failed == len(SYMBOLS) and not expect:
        raise SystemExit("all symbols failed")


def warm_up():
    """Download 1H / 4H data between 5m closes, so it does not delay a signal."""
    for symbol in SYMBOLS:
        for interval in ("1h", "4h"):
            try:
                htf_levels(symbol, interval, int(time.time() * 1000))
            except Exception as e:
                print(symbol, "error:", type(e).__name__)


def main():
    sent = json.load(open(STATE)) if os.path.exists(STATE) else []
    if os.environ.get("TEST") == "true":
        send("✅ ربات باکس‌های نقدینگی وصل شد")
    if "loop" not in sys.argv:
        return run(sent)
    run(sent)
    while True:                                       # own computer: wake 1s after every 5m close
        warm_up()
        time.sleep(300 - time.time() % 300 + 1)
        run(sent, int(time.time()) // 300 * 300_000 - MS["5m"])


if __name__ == "__main__":
    main()
