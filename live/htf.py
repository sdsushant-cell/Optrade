"""Read-only: do higher timeframes give the NSE stocks screen an edge? 15, 30 and 60-minute candles; simple setups.

For the stocks the screen has traded, about two months of 1-minute candles are rebuilt into 15/30/60-minute bars.
Indicators run continuously across days, so a 1-hour EMA 21 has a real history; VWAP and levels reset each day.
Setups, judged on each bar's close and entered at that close:
  ema        EMA 9/21 crossover, nothing else
  ema_vwap   the same, only on the VWAP side of the day
  pivot      close crosses a floor pivot (P, R1, R2, S1, S2) or the previous day's high or low
  pivot_tr   the same, with EMA 9 over 21 (under for shorts) and on the VWAP side
  va_break   close breaks above the previous day's value-area high (long) or below its low (short)
  va_80      the "80% rule": the day opens outside yesterday's value area, then a close back inside it trades toward the other edge
  poc_tr     close crosses yesterday's point of control (POC) with the EMA trend
Exits on the 1-minute bars after entry: stop 1.5 ATR of the timeframe, target 3 ATR (va_80: the far edge of the value area),
trail from +1.5 ATR with a 1 ATR gap, square-off at 15:15; nothing is held overnight.
Costs: the screen's own intraday charges formula plus a 0.03% spread, at ₹50,000 and at ₹2,00,000 a trade (brokerage is capped at ₹20 an order).
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

from upstox import Rest, cached_token
from universe import load_universe

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DATA = Path(os.getenv("DATA_DIR", "/data"))
SPREAD = 0.03                      # % of price, paid once per round trip
SQUARE = 360                       # 15:15, minutes after 09:15
LAST_ENTRY = 345                   # 15:00
TFS = [15, 30, 60]
SETUPS = ["ema", "ema_vwap", "pivot", "pivot_tr", "va_break", "va_80", "poc_tr"]


def charges_pct(price: float, budget: float, ret_pct: float) -> float:
    """Round-trip intraday charges as % of the entry notional (same formula as the screen), plus the spread."""
    qty = max(1, int(budget // price))
    b, s = price * qty, price * (1 + ret_pct / 100) * qty
    brok = min(20, b * 0.0003) + min(20, s * 0.0003)
    exch = (b + s) * 0.0000297
    sebi = (b + s) * 1e-6
    chg = brok + s * 0.00025 + exch + sebi + b * 0.00003 + 0.18 * (brok + exch + sebi)
    return chg / b * 100 + SPREAD


def enc(k: str) -> str:
    return k.replace("|", "%7C").replace(" ", "%20").replace("&", "%26")


def fetch(rest: Rest, key: str) -> pd.DataFrame:
    today = dt.datetime.now(IST).date()
    rows = []
    for a, b in ((today - dt.timedelta(days=29), today), (today - dt.timedelta(days=58), today - dt.timedelta(days=30))):
        try:
            rows += rest.get(f"/v3/historical-candle/{enc(key)}/minutes/1/{b.isoformat()}/{a.isoformat()}")["data"]["candles"]
        except Exception as e:
            print(f"  history {key} {a}: {e}")
        time.sleep(0.2)
    try:
        rows += rest.get(f"/v3/historical-candle/intraday/{enc(key)}/minutes/1")["data"]["candles"]
    except Exception:
        pass
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame([r[:6] for r in rows], columns=["t", "o", "h", "l", "c", "v"])
    df["t"] = pd.to_datetime(df["t"]).dt.tz_convert("Asia/Kolkata")
    df = df.drop_duplicates("t").sort_values("t").set_index("t").astype(float)
    return df.between_time("09:15", "15:29")


def profile(g: pd.DataFrame) -> tuple[float, float, float]:
    """Previous-day volume profile from 1-minute bars: (POC, VAH, VAL), 70% value area. Each bar's volume is spread evenly over its range."""
    px = g["c"].iat[-1]
    step = max(0.05, round(px * 0.0005, 2))
    lo, hi = g["l"].min(), g["h"].max()
    nb = int((hi - lo) / step) + 1
    vol = np.zeros(nb)
    for l, h, v in zip(g["l"].to_numpy(), g["h"].to_numpy(), g["v"].to_numpy()):
        a, b = int((l - lo) / step), int((h - lo) / step)
        vol[a:b + 1] += v / (b - a + 1)
    poc = int(vol.argmax())
    tot, inside, i, j = vol.sum(), vol[poc], poc, poc
    while inside < 0.7 * tot and (i > 0 or j < nb - 1):
        up = vol[j + 1] if j < nb - 1 else -1
        dn = vol[i - 1] if i > 0 else -1
        if up >= dn:
            j += 1
            inside += up
        else:
            i -= 1
            inside += dn
    return lo + (poc + 0.5) * step, lo + (j + 1) * step, lo + i * step


def build(df: pd.DataFrame, tf: int):
    """Bars of tf minutes across all days with continuous indicators, plus per-day levels and the 1-minute bars."""
    days = sorted(set(df.index.date))
    bars, levels, mins = [], {}, {}
    prev = None
    for d in days:
        g = df[df.index.date == d]
        if len(g) < 200:
            prev = None
            continue
        m = np.array([(t.hour * 60 + t.minute) - 555 for t in g.index])
        v = g["v"].to_numpy()
        tp = (g["h"].to_numpy() + g["l"].to_numpy() + g["c"].to_numpy()) / 3
        vw = np.cumsum(tp * v) / np.maximum(np.cumsum(v), 1e-9)
        mins[d] = {"m": m, "h": g["h"].to_numpy(), "l": g["l"].to_numpy(), "c": g["c"].to_numpy()}
        if prev is not None:
            ph, pl, pc = prev["h"].max(), prev["l"].min(), prev["c"].iat[-1]
            p = (ph + pl + pc) / 3
            poc, vah, val = profile(prev)
            levels[d] = {"piv": {"P": p, "R1": 2 * p - pl, "S1": 2 * p - ph, "R2": p + ph - pl, "S2": p - ph + pl, "PDH": ph, "PDL": pl},
                         "poc": poc, "vah": vah, "val": val, "open": g["o"].iat[0]}
        prev = g
        b = m // tf
        for k in np.unique(b):
            ix = np.where(b == k)[0]
            bars.append({"d": d, "end": int(m[ix[-1]]), "o": g["o"].iat[ix[0]], "h": g["h"].iloc[ix].max(), "l": g["l"].iloc[ix].min(),
                         "c": g["c"].iat[ix[-1]], "vw": vw[ix[-1]], "i1": int(ix[-1])})
    if not bars:
        return None
    B = pd.DataFrame(bars)
    c = B["c"]
    B["e9"], B["e21"] = c.ewm(span=9, adjust=False).mean(), c.ewm(span=21, adjust=False).mean()
    pc = c.shift(1).fillna(c)
    tr = np.maximum.reduce([B["h"] - B["l"], (B["h"] - pc).abs(), (B["l"] - pc).abs()])
    B["atr"] = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean()
    return B, levels, mins


def signal(B, i, s, lv) -> tuple[int, float | None]:
    """(+1 long / -1 short / 0, optional price target) for setup s on bar i."""
    c, pc = B["c"][i], B["c"][i - 1]
    e9, e21, pe9, pe21, vw = B["e9"][i], B["e21"][i], B["e9"][i - 1], B["e21"][i - 1], B["vw"][i]
    x = 1 if pe9 <= pe21 and e9 > e21 else -1 if pe9 >= pe21 and e9 < e21 else 0
    if s == "ema":
        return x, None
    if s == "ema_vwap":
        return (x if (x > 0 and c > vw) or (x < 0 and c < vw) else 0), None
    if lv is None:
        return 0, None
    if s in ("pivot", "pivot_tr"):
        for v in lv["piv"].values():
            if pc <= v < c and (s == "pivot" or (e9 > e21 and c > vw)):
                return 1, None
            if pc >= v > c and (s == "pivot" or (e9 < e21 and c < vw)):
                return -1, None
        return 0, None
    if s == "va_break":
        return (1 if pc <= lv["vah"] < c else -1 if pc >= lv["val"] > c else 0), None
    if s == "va_80":
        if lv["open"] < lv["val"] and pc <= lv["val"] < c:
            return 1, lv["vah"]
        if lv["open"] > lv["vah"] and pc >= lv["vah"] > c:
            return -1, lv["val"]
        return 0, None
    if s == "poc_tr":
        return (1 if pc <= lv["poc"] < c and e9 > e21 else -1 if pc >= lv["poc"] > c and e9 < e21 else 0), None
    return 0, None


def manage(mn, j0, side, e, atr, tgt_px) -> tuple[float, int]:
    """Walk the 1-minute bars after entry. Returns (gross % in the trade's favour, exit minute index)."""
    stop = e - side * 1.5 * atr
    tgt = tgt_px if tgt_px else e + side * 3 * atr
    best = e
    h, l, c, m = mn["h"], mn["l"], mn["c"], mn["m"]
    for j in range(j0 + 1, len(c)):
        if (l[j] <= stop) if side > 0 else (h[j] >= stop):
            return side * (stop - e) / e * 100, j
        if (h[j] >= tgt) if side > 0 else (l[j] <= tgt):
            return side * (tgt - e) / e * 100, j
        best = max(best, h[j]) if side > 0 else min(best, l[j])
        if side * (best - e) >= 1.5 * atr:
            ns = best - side * atr
            stop = max(stop, ns) if side > 0 else min(stop, ns)
        if m[j] >= SQUARE:
            return side * (c[j] - e) / e * 100, j
    return side * (c[-1] - e) / e * 100, len(c) - 1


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
    raw = {}
    for s in names:
        df = fetch(rest, unds[s].spot_key)
        if not df.empty:
            raw[s] = df
    ndays = len({d for df in raw.values() for d in set(df.index.date)})
    print(f"{len(raw)} stocks, {ndays} sessions of 1-minute candles\n")
    print(f"{'tf':>3s} {'setup':9s} {'trades':>6s} {'/day':>5s} {'win%':>5s} {'gross%':>7s} {'net% 50k':>8s} {'net% 2L':>8s} "
          f"{'₹/trade 50k':>11s} {'₹/day 50k':>9s} {'PF 50k':>6s}  {'long net%':>9s} {'short net%':>10s}")
    best = []
    for tf in TFS:
        built = {s: build(df, tf) for s, df in raw.items()}
        for st in SETUPS:
            res = []
            for s, bx in built.items():
                if bx is None:
                    continue
                B, levels, mins = bx
                Bn = {k: B[k].to_numpy() for k in ("c", "e9", "e21", "vw", "atr", "end", "i1")}
                busy_until = (None, -1)
                for i in range(25, len(B)):
                    d = B["d"].iat[i]
                    if Bn["end"][i] + 1 > LAST_ENTRY or d not in mins:
                        continue
                    if busy_until[0] == d and Bn["i1"][i] <= busy_until[1]:
                        continue
                    side, tp = signal(Bn, i, st, levels.get(d))
                    if not side:
                        continue
                    e, atr = Bn["c"][i], Bn["atr"][i]
                    if not atr > 0:
                        continue
                    if tp is not None and side * (tp - e) <= 0:
                        continue
                    g, j = manage(mins[d], Bn["i1"][i], side, e, atr, tp)
                    busy_until = (d, j)
                    res.append((g, side, charges_pct(e, 50000, g), charges_pct(e, 200000, g)))
            if not res:
                print(f"{tf:3d} {st:9s} {0:6d}")
                continue
            g = np.array([x[0] for x in res])
            n50 = g - np.array([x[2] for x in res])
            n2l = g - np.array([x[3] for x in res])
            pf = n50[n50 > 0].sum() / max(-n50[n50 < 0].sum(), 1e-9)
            lg = [n for n, x in zip(n50, res) if x[1] > 0]
            sh = [n for n, x in zip(n50, res) if x[1] < 0]
            mm = lambda a: np.mean(a) if len(a) else 0
            print(f"{tf:3d} {st:9s} {len(g):6d} {len(g) / ndays:5.1f} {100 * (n50 > 0).mean():5.1f} {g.mean():+7.3f} {n50.mean():+8.3f} {n2l.mean():+8.3f} "
                  f"{n50.mean() / 100 * 50000:+11.0f} {n50.sum() / 100 * 50000 / ndays:+9.0f} {pf:6.2f}  {mm(lg):+9.3f} {mm(sh):+10.3f}")
            best.append((n2l.mean(), tf, st, len(g)))
        print()
    print("best by net % at ₹2L a trade:")
    for r, tf, st, n in sorted(best, reverse=True)[:6]:
        print(f"  {tf}-min {st}: {r:+.3f}% over {n} trades")
    return 0


if __name__ == "__main__":
    sys.exit(main())
