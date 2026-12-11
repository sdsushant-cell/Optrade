"""Read-only setup study: replay the last few weeks of 1-minute candles and compare entry setups.

Run on the Fly machine (fly-power action backtest); it only reads candles from Upstox and places nothing.
Every setup uses the same exits, set in the underlying's own 1-minute ATR so indices and stocks compare:
stop 1.2 ATR, target 2 ATR, trail once +1 ATR with a 0.7 ATR gap, time stop after 8 min if under +0.3 ATR,
opposite EMA 9/21 cross, flat by 15:15. Results are in R (one R = the stop distance), less 0.1 R for costs.
A CE needs the underlying to rise and a PE to fall, so R in the underlying is a fair proxy for an ATM option.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time
from collections import defaultdict

import numpy as np
import pandas as pd

from upstox import Rest, cached_token
from universe import load_universe

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
STOCKS = ["HDFCBANK", "ICICIBANK", "RELIANCE", "SBIN", "INFY", "TCS", "AXISBANK", "KOTAKBANK", "LT", "BHARTIARTL", "ITC",
          "BAJFINANCE", "M&M", "MARUTI", "SUNPHARMA", "TITAN", "HINDUNILVR", "TATASTEEL", "ETERNAL", "ADANIENT"]
STOP, TGT, TRIG, GAP, COST, TBARS = 1.2, 2.0, 1.0, 0.7, 0.1, 8
# (candle minutes, stop ATR, target ATR, trail trigger ATR, trail gap ATR, time-stop bars)
CONFIGS = [(1, 1.2, 2.0, 1.0, 0.7, 8), (1, 2.0, 4.0, 2.0, 1.2, 15), (3, 1.2, 2.0, 1.0, 0.7, 5), (3, 1.5, 3.0, 1.5, 1.0, 8),
           (5, 1.2, 2.0, 1.0, 0.7, 4), (5, 1.5, 3.0, 1.5, 1.0, 6)]
LAST_ENTRY, SQUARE = 345, 360          # minutes after 09:15
ROOM = 1.5                              # ATRs of clear space to the next level that the room filter asks for


def enc(k: str) -> str:
    return k.replace("|", "%7C").replace(" ", "%20").replace("&", "%26")


def fetch(rest: Rest, key: str, days: int) -> pd.DataFrame:
    today = dt.datetime.now(IST).date()
    rows = []
    try:
        d = rest.get(f"/v3/historical-candle/{enc(key)}/minutes/1/{today.isoformat()}/{(today - dt.timedelta(days=days)).isoformat()}")
        rows += d["data"]["candles"]
    except Exception as e:
        print(f"  history {key}: {e}")
    try:
        rows += rest.get(f"/v3/historical-candle/intraday/{enc(key)}/minutes/1")["data"]["candles"]
    except Exception as e:
        print(f"  intraday {key}: {e}")
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["t", "o", "h", "l", "c", "v", "oi"][:len(rows[0])])
    df["t"] = pd.to_datetime(df["t"]).dt.tz_convert("Asia/Kolkata")
    df = df.drop_duplicates("t").sort_values("t").set_index("t")
    return df[["o", "h", "l", "c", "v"]].astype(float)


def ema(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def day_frame(d: pd.DataFrame, prev: tuple | None) -> pd.DataFrame:
    d = d.copy()
    o, h, l, c, v = (d[k].to_numpy() for k in "ohlcv")
    if v.sum() <= 0:
        v = np.ones_like(c)
    d["e9"], d["e21"], d["s20"] = ema(c, 9), ema(c, 21), pd.Series(c).rolling(20).mean().to_numpy()
    tp = (h + l + c) / 3
    cpv, cv = np.cumsum(tp * v), np.cumsum(v)
    d["vw"] = cpv / cv
    ch = np.diff(c, prepend=c[0])
    g = pd.Series(np.maximum(ch, 0)).ewm(alpha=1 / 14, adjust=False).mean()
    ls = pd.Series(np.maximum(-ch, 0)).ewm(alpha=1 / 14, adjust=False).mean()
    d["rsi"] = (100 - 100 / (1 + g / ls.replace(0, 1e-9))).to_numpy()
    tr = np.maximum.reduce([h - l, np.abs(h - np.roll(c, 1)), np.abs(l - np.roll(c, 1))])
    tr[0] = h[0] - l[0]
    d["atr"] = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    d["hh30"] = pd.Series(h).rolling(30, min_periods=5).max().shift(1).to_numpy()   # recent swing high, before this bar
    d["ll30"] = pd.Series(l).rolling(30, min_periods=5).min().shift(1).to_numpy()
    d["dh"] = pd.Series(h).cummax().shift(1).to_numpy()                             # day's high so far, before this bar
    d["dl"] = pd.Series(l).cummin().shift(1).to_numpy()
    # anchored VWAPs: from the bar that made today's low (buyers' average) and today's high (sellers' average)
    lo_i, hi_i = run_extreme(l, np.less), run_extreme(h, np.greater)
    base_pv, base_v = np.concatenate([[0], cpv]), np.concatenate([[0], cv])
    idx = np.arange(len(c))
    d["avl"] = (cpv - base_pv[lo_i]) / (cv - base_v[lo_i])
    d["avh"] = (cpv - base_pv[hi_i]) / (cv - base_v[hi_i])
    d["avh"] = np.where(hi_i == idx, np.nan, d["avh"])     # the anchor bar itself says nothing yet
    d["avl"] = np.where(lo_i == idx, np.nan, d["avl"])
    if prev:
        ph, pl, pc = prev
        p = (ph + pl + pc) / 3
        lv = {"P": p, "R1": 2 * p - pl, "S1": 2 * p - ph, "R2": p + ph - pl, "S2": p - ph + pl, "PDH": ph, "PDL": pl}
    else:
        lv = {}
    d.attrs["levels"] = lv
    d["m"] = [(t.hour * 60 + t.minute) - 555 for t in d.index]
    return Frame(d)


class Col(np.ndarray):
    @property
    def iat(self):
        return self


class Frame(dict):
    """Columns as plain arrays (pandas .iat in the bar loops is far too slow on a small machine)."""
    def __init__(self, df: pd.DataFrame):
        super().__init__({k: df[k].to_numpy(dtype=float).view(Col) for k in df.columns})
        self.index, self.attrs, self.n = df.index, df.attrs, len(df)

    def __len__(self):
        return self.n


def run_extreme(x: np.ndarray, better) -> np.ndarray:
    """Index of the running minimum (better=np.less) or maximum so far, at every bar."""
    out = np.zeros(len(x), dtype=int)
    for i in range(1, len(x)):
        out[i] = i if better(x[i], x[out[i - 1]]) else out[i - 1]
    return out


def res_above(d, i, x) -> tuple[float, str]:
    """Nearest resistance above price x at bar i: pivots, previous day's high, the day's high, the 30-min swing high."""
    cands = [(v, k) for k, v in d.attrs["levels"].items()] + [(d["dh"].iat[i], "day high"), (d["hh30"].iat[i], "30-min swing high")]
    cands = [(v, k) for v, k in cands if v == v and v > x]
    return min(cands) if cands else (np.inf, "")


def sup_below(d, i, x) -> tuple[float, str]:
    cands = [(v, k) for k, v in d.attrs["levels"].items()] + [(d["dl"].iat[i], "day low"), (d["ll30"].iat[i], "30-min swing low")]
    cands = [(v, k) for v, k in cands if v == v and v < x]
    return max(cands) if cands else (-np.inf, "")


def room(d, i, up) -> float:
    """Clear space, in ATRs, from the close to the next level in the trade's direction."""
    x, a = d["c"].iat[i], d["atr"].iat[i]
    lvl = res_above(d, i, x)[0] if up else sup_below(d, i, x)[0]
    return abs(lvl - x) / a if a > 0 else 0


def crossed(d, i, a, b) -> int:
    """+1 if series a crossed above b on bar i, -1 below, else 0. b may be a column or a float."""
    pa, ca = d[a].iat[i - 1], d[a].iat[i]
    pb, cb = (d[b].iat[i - 1], d[b].iat[i]) if isinstance(b, str) else (b, b)
    if pb != pb or cb != cb:
        return 0
    return 1 if pa <= pb and ca > cb else -1 if pa >= pb and ca < cb else 0


def trend(d, i, up) -> bool:
    c, vw, e9, e21 = d["c"].iat[i], d["vw"].iat[i], d["e9"].iat[i], d["e21"].iat[i]
    return (c > vw and e9 > e21) if up else (c < vw and e9 < e21)


# ---------- setups: each returns +1 (CE), -1 (PE) or 0 for bar i ----------
def s_current(d, i):
    x = crossed(d, i, "e9", "e21")
    if not x:
        return 0
    up, c, r = x > 0, d["c"].iat[i], d["rsi"].iat[i]
    ok = (c > d["vw"].iat[i] and 50 <= r <= 72) if up else (c < d["vw"].iat[i] and 28 <= r <= 50)
    return x if ok else 0


def s_sma20_cross(d, i):
    x = crossed(d, i, "c", "s20")
    if not x:
        return 0
    r = d["rsi"].iat[i]
    return x if trend(d, i, x > 0) and (r <= 72 if x > 0 else r >= 28) else 0


def s_sma20_pullback(d, i):
    """In a trend, the bar dips to the 20 SMA and closes back on the trend side, in the trend's colour."""
    s, o, h, l, c = d["s20"].iat[i], d["o"].iat[i], d["h"].iat[i], d["l"].iat[i], d["c"].iat[i]
    if s == s and trend(d, i, True) and d["s20"].iat[i] > d["s20"].iat[i - 5] and l <= s * 1.0003 and c > s and c > o:
        return 1
    if s == s and trend(d, i, False) and d["s20"].iat[i] < d["s20"].iat[i - 5] and h >= s * 0.9997 and c < s and c < o:
        return -1
    return 0


def s_pivot_break(d, i):
    """Close breaks through a pivot level (P, R1, R2, S1, S2, PDH, PDL) in the trend's direction."""
    c, pc = d["c"].iat[i], d["c"].iat[i - 1]
    for k, v in d.attrs["levels"].items():
        if pc <= v < c and trend(d, i, True):
            return 1
        if pc >= v > c and trend(d, i, False):
            return -1
    return 0


def s_pivot_bounce(d, i):
    """Bar tests a support level (or resistance) within 0.2 ATR and closes back away from it, with the trend."""
    o, h, l, c, a = d["o"].iat[i], d["h"].iat[i], d["l"].iat[i], d["c"].iat[i], d["atr"].iat[i]
    for k, v in d.attrs["levels"].items():
        if l <= v + 0.2 * a and c > v and c > o and d["c"].iat[i] > d["vw"].iat[i]:
            return 1
        if h >= v - 0.2 * a and c < v and c < o and d["c"].iat[i] < d["vw"].iat[i]:
            return -1
    return 0


def s_avwap(d, i):
    """Anchored VWAP: price reclaims the sellers' average (anchored at today's high) or loses the buyers' (at today's low)."""
    x = crossed(d, i, "c", "avh")
    if x > 0 and d["e9"].iat[i] > d["e21"].iat[i]:
        return 1
    x = crossed(d, i, "c", "avl")
    if x < 0 and d["e9"].iat[i] < d["e21"].iat[i]:
        return -1
    return 0


def s_avwap_hold(d, i):
    """Pullback that holds the buyers' anchored VWAP (from today's low) in an uptrend, or the sellers' in a downtrend."""
    o, h, l, c, a = d["o"].iat[i], d["h"].iat[i], d["l"].iat[i], d["c"].iat[i], d["atr"].iat[i]
    al, ah = d["avl"].iat[i], d["avh"].iat[i]
    if al == al and trend(d, i, True) and l <= al + 0.3 * a and c > al and c > o:
        return 1
    if ah == ah and trend(d, i, False) and h >= ah - 0.3 * a and c < ah and c < o:
        return -1
    return 0


SETUPS = {"A current (EMA 9/21 + VWAP + RSI)": s_current, "B 20 SMA cross with trend": s_sma20_cross,
          "C 20 SMA pullback in trend": s_sma20_pullback, "D pivot breakout": s_pivot_break, "E pivot bounce": s_pivot_bounce,
          "F anchored VWAP reclaim": s_avwap, "G anchored VWAP pullback hold": s_avwap_hold}


def simulate(d, i, side) -> tuple[float, str, int]:
    """Same exits for every setup. Returns (R net of costs, exit reason)."""
    a = d["atr"].iat[i]
    e = d["c"].iat[i]
    stop = e - side * STOP * a
    best = e
    n = len(d)
    for j in range(i + 1, n):
        h, l, c, m = d["h"].iat[j], d["l"].iat[j], d["c"].iat[j], d["m"].iat[j]
        hit_stop = l <= stop if side > 0 else h >= stop
        if hit_stop:
            return side * (stop - e) / (STOP * a) - COST, ("trail" if side * (stop - e) > -STOP * a + 1e-9 else "stop"), j
        tgt = e + side * TGT * a
        if (h >= tgt if side > 0 else l <= tgt):
            return TGT / STOP - COST, "target", j
        best = max(best, h) if side > 0 else min(best, l)
        if side * (best - e) >= TRIG * a:
            stop = max(stop, best - GAP * a) if side > 0 else min(stop, best + GAP * a)
        if j - i >= TBARS and side * (c - e) < 0.3 * a and side * (best - e) < TRIG * a:
            return side * (c - e) / (STOP * a) - COST, "time", j
        x = crossed(d, j, "e9", "e21")
        if x == -side:
            return side * (c - e) / (STOP * a) - COST, "opposite cross", j
        if m >= SQUARE:
            return side * (c - e) / (STOP * a) - COST, "close", j
    c = d["c"].iat[n - 1]
    return side * (c - e) / (STOP * a) - COST, "data end", n - 1


def resample(g: pd.DataFrame, tf: int) -> pd.DataFrame:
    if tf == 1:
        return g
    return g.resample(f"{tf}min", origin="start_day", offset="15min", label="left").agg(
        {"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum"}).dropna()


def run(data, tf, focus_on=False):
    res = defaultdict(list)
    focus, ndays = [], set()
    warm = max(22, 60 // tf)
    for sym, kind, df in data:
        prev = None
        last = max(df.index.date)
        for day, g in df.groupby(df.index.date):
            g = g.between_time("09:15", "15:29")
            if len(g) < 60:
                continue
            ndays.add(day)
            d = day_frame(resample(g, tf), prev)
            prev = (g["h"].max(), g["l"].min(), g["c"].iat[-1])
            busy = {}
            for i in range(min(warm, 22), len(d)):
                if d["m"].iat[i] + tf >= LAST_ENTRY or not d["atr"].iat[i] > 0:
                    continue
                for name, fn in SETUPS.items():
                    side = fn(d, i)
                    if not side:
                        continue
                    rm = room(d, i, side > 0)
                    for variant in ("all", "room"):
                        if variant == "room" and rm < ROOM:
                            continue
                        k = (name, variant)
                        if busy.get(k, -1) >= i:
                            continue
                        r, why, j = simulate(d, i, side)
                        busy[k] = j
                        res[k].append((r, why, sym, kind, d.index[i], side))
                    if focus_on and sym in ("NIFTY", "HDFCBANK") and day >= last - dt.timedelta(days=1) and name.startswith("A"):
                        lvl, lname = (res_above if side > 0 else sup_below)(d, i, d["c"].iat[i])
                        r, why, _ = simulate(d, i, side)
                        focus.append(f"{sym} {d.index[i]:%d-%b %H:%M} {'CE' if side > 0 else 'PE'} at {d['c'].iat[i]:,.2f}; next "
                                     f"{'resistance' if side > 0 else 'support'} {lname} {lvl:,.2f} is {rm:.1f} ATR away -> "
                                     f"{r:+.2f}R ({why}){'  [room filter would SKIP]' if rm < ROOM else ''}")
    return res, max(len(ndays), 1), focus


def report(res, nd):
    print(f"{'setup':38s} {'filter':6s} {'trades':>6s} {'/day':>5s} {'win%':>5s} {'avgR':>6s} {'PF':>5s} {'index':>6s} {'stock':>6s} {'<10:30':>6s}")
    for name in SETUPS:
        for variant in ("all", "room"):
            t = res[(name, variant)]
            if not t:
                continue
            r = np.array([x[0] for x in t])
            pf = r[r > 0].sum() / max(-r[r < 0].sum(), 1e-9)
            ix = [x[0] for x in t if x[3] == "index"]
            st = [x[0] for x in t if x[3] == "stock"]
            early = [x[0] for x in t if (x[4].hour, x[4].minute) < (10, 30)]
            m = lambda a: np.mean(a) if a else 0
            print(f"{name:38s} {variant:6s} {len(r):6d} {len(r) / nd:5.1f} {100 * (r > 0).mean():5.1f} {r.mean():+6.3f} {pf:5.2f} "
                  f"{m(ix):+6.3f} {m(st):+6.3f} {m(early):+6.3f}")


def main() -> int:
    global STOP, TGT, TRIG, GAP, TBARS
    days = int(os.getenv("BT_DAYS", "28"))
    token = cached_token()
    if not token:
        print("NO TOKEN: log in with Upstox on the dashboard today, then run this again.")
        return 2
    rest = Rest(token)
    unds = load_universe()
    names = ["NIFTY", "BANKNIFTY"] + [s for s in STOCKS if s in unds]
    data = []
    for sym in names:
        u = unds[sym]
        df = fetch(rest, u.fut_key if u.kind == "index" else u.spot_key, days)   # index futures carry the volume for VWAP
        time.sleep(0.3)
        if not df.empty:
            data.append((sym, u.kind, df))
    print(f"{len(data)} underlyings over {days} calendar days; R = stop distance; {COST}R cost taken off every trade\n")
    focus = []
    for n, (tf, STOP, TGT, TRIG, GAP, TBARS) in enumerate(CONFIGS):
        res, nd, f = run(data, tf, focus_on=(n == 0))
        focus = focus or f
        print(f"=== {tf}-min candles, stop {STOP} ATR, target {TGT} ATR, trail at +{TRIG} gap {GAP}, time stop {TBARS} bars ({nd} sessions)")
        report(res, nd)
        print()
    print("current setup on Nifty and HDFC Bank, last two sessions (1-min, first config):")
    for f in focus:
        print("  " + f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
