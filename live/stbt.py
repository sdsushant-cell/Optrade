"""Read-only: replay recent 1-minute candles for the stocks the NSE stocks screen has traded and compare fixes.

Exits are in % of price, as on the screen, and every trade pays 0.13% round trip (0.106% charges on ₹50k + 0.03% spread),
the averages measured on its 114 real paper trades. Run on the Fly machine (fly-power action in-backtest), next to bt.py.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

import bt
from upstox import Rest, cached_token
from universe import load_universe

COST = 0.13          # % of price, round trip
BUDGET = 50000
DATA = Path(os.getenv("DATA_DIR", "/data"))


def sim(d, i, side, cfg):
    """Percent exits like the screen. Returns (net %, reason, exit bar)."""
    sl, tgt, trig, gap, tbars, opp = cfg["sl"], cfg["tgt"], cfg["trig"], cfg["gap"], cfg["tbars"], cfg["opp"]
    e = d["c"][i]
    stop = e * (1 - side * sl / 100)
    best = e
    n = len(d)
    for j in range(i + 1, n):
        h, l, c, m = d["h"][j], d["l"][j], d["c"][j], d["m"][j]
        if (l <= stop) if side > 0 else (h >= stop):
            return side * (stop - e) / e * 100 - COST, "stop" if side * (stop - e) < 0 else "trail", j
        tp = e * (1 + side * tgt / 100)
        if (h >= tp) if side > 0 else (l <= tp):
            return tgt - COST, "target", j
        best = max(best, h) if side > 0 else min(best, l)
        if side * (best - e) / e * 100 >= trig:
            ns = best * (1 - side * gap / 100)
            stop = max(stop, ns) if side > 0 else min(stop, ns)
        g = side * (c - e) / e * 100
        if j - i >= tbars and g < 0.1:
            return g - COST, "time", j
        if opp and bt.crossed(d, j, "e9", "e21") == -side:
            return g - COST, "opposite", j
        if m >= bt.SQUARE:
            return g - COST, "close", j
    return side * (d["c"][n - 1] - e) / e * 100 - COST, "end", n - 1


def ema_cross(d, i, cfg):
    x = bt.crossed(d, i, "e9", "e21")
    if not x:
        return 0
    up, c, r = x > 0, d["c"][i], d["rsi"][i]
    ok = (c > d["vw"][i] and 50 <= r <= 72) if up else (c < d["vw"][i] and 28 <= r <= 50)
    if ok and cfg.get("gapmin") and abs(d["e9"][i] - d["e21"][i]) / c * 100 < cfg["gapmin"]:
        return 0
    return x if ok else 0


def setup(name):
    return {"ema": ema_cross, "pivot": lambda d, i, cfg: bt.s_pivot_break(d, i), "sma20pb": lambda d, i, cfg: bt.s_sma20_pullback(d, i)}[name]


C = lambda **k: {"tf": 1, "setup": "ema", "sl": 0.5, "tgt": 1.0, "trig": 0.5, "gap": 0.3, "tbars": 15, "opp": True, "room": 0, "until": 345, **k}
CONFIGS = [
    ("1  today's screen: 1-min EMA cross, opposite-cross exit", C()),
    ("2  same, no opposite-cross exit", C(opp=False)),
    ("3  same + room filter", C(opp=False, room=1.5)),
    ("4  5-min EMA cross, opp exit on 5-min, 30-min time stop", C(tf=5, tbars=6)),
    ("5  5-min EMA cross, no opp exit, sl .7 tgt 1.5", C(tf=5, tbars=6, opp=False, sl=0.7, tgt=1.5, trig=0.7, gap=0.4)),
    ("6  5-min EMA cross + room, sl .7 tgt 1.5", C(tf=5, tbars=6, opp=False, sl=0.7, tgt=1.5, trig=0.7, gap=0.4, room=1.5)),
    ("7  5-min EMA cross + room, entries until 11:30", C(tf=5, tbars=6, opp=False, sl=0.7, tgt=1.5, trig=0.7, gap=0.4, room=1.5, until=135)),
    ("8  15-min EMA cross, sl 1 tgt 2, 60-min time stop", C(tf=15, tbars=4, opp=True, sl=1.0, tgt=2.0, trig=1.0, gap=0.5)),
    ("9  5-min pivot breakout + room, sl .7 tgt 1.5", C(tf=5, setup="pivot", tbars=6, opp=False, sl=0.7, tgt=1.5, trig=0.7, gap=0.4, room=1.5)),
    ("10 5-min 20-SMA pullback + room, sl .7 tgt 1.5", C(tf=5, setup="sma20pb", tbars=6, opp=False, sl=0.7, tgt=1.5, trig=0.7, gap=0.4, room=1.5)),
    ("11 1-min EMA cross, EMA gap >= 0.03%, no opp exit", C(opp=False, gapmin=0.03)),
]


def main() -> int:
    token = cached_token()
    if not token:
        print("NO TOKEN: log in with Upstox on the dashboard today, then run this again.")
        return 2
    rest = Rest(token)
    db = sqlite3.connect(f"file:{DATA / 'optrade.db'}?mode=ro", uri=True)
    syms = [s for (s,) in db.execute("SELECT DISTINCT sym FROM trades WHERE book='in'")]
    unds = load_universe()
    names = [s for s in syms if s in unds]
    print(f"{len(syms)} stocks traded on the screen; {len(names)} with an Upstox key here; cost {COST}% a trade\n")
    data = []
    for s in names:
        df = bt.fetch(rest, unds[s].spot_key, 28)
        time.sleep(0.25)
        if not df.empty:
            data.append((s, df))
    days = set()
    print(f"{'config':58s} {'trades':>6s} {'/day':>5s} {'win%':>5s} {'avg net%':>8s} {'₹/trade':>8s} {'₹/day':>8s}  exits")
    for label, cfg in CONFIGS:
        fn = setup(cfg["setup"])
        res = []
        for s, df in data:
            prev = None
            for day, g in df.groupby(df.index.date):
                g = g.between_time("09:15", "15:29")
                if len(g) < 60:
                    continue
                days.add(day)
                d = bt.day_frame(bt.resample(g, cfg["tf"]), prev)
                prev = (g["h"].max(), g["l"].min(), g["c"].iat[-1])
                busy = -1
                for i in range(max(10, 22 if cfg["tf"] == 1 else 6), len(d)):
                    if i <= busy or d["m"][i] + cfg["tf"] >= min(bt.LAST_ENTRY, cfg["until"]) or not d["atr"][i] > 0:
                        continue
                    side = fn(d, i, cfg)
                    if not side:
                        continue
                    if cfg["room"] and bt.room(d, i, side > 0) < cfg["room"]:
                        continue
                    r, why, j = sim(d, i, side, cfg)
                    busy = j
                    res.append((r, why, s, day))
        nd = max(len(days), 1)
        if not res:
            print(f"{label:58s} {0:6d}")
            continue
        r = np.array([x[0] for x in res])
        ex = defaultdict(int)
        for x in res:
            ex[x[1]] += 1
        print(f"{label:58s} {len(r):6d} {len(r) / nd:5.1f} {100 * (r > 0).mean():5.1f} {r.mean():+8.3f} {r.mean() / 100 * BUDGET:+8.0f} "
              f"{r.sum() / 100 * BUDGET / nd:+8.0f}  " + ", ".join(f"{k} {v}" for k, v in sorted(ex.items(), key=lambda kv: -kv[1])))
    print(f"\n{len(days)} sessions, {len(data)} stocks. ₹/day assumes every signal is taken with ₹{BUDGET:,} (no max-open or trade cap).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
