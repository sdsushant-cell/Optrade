"""Read-only: every NSE stocks screen trade so far, and where the money went. Run on the Fly machine (fly-power action in-diag)."""
from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict
from pathlib import Path

DATA = Path(os.getenv("DATA_DIR", "/data"))
BOOK = os.getenv("BOOK", "in")
db = sqlite3.connect(f"file:{DATA / 'optrade.db'}?mode=ro", uri=True)
T = [json.loads(d) for (d,) in db.execute("SELECT data FROM trades WHERE book=? ORDER BY date, n", (BOOK,))]
for t in T:
    if isinstance(t.get("settings"), str):
        try:
            t["settings"] = json.loads(t["settings"])
        except ValueError:
            t["settings"] = {}
for name in (f"settings_{BOOK}.json",):
    p = DATA / name
    print(f"{name}: {p.read_text() if p.exists() else '(none)'}")
if not T:
    print("no trades")
    raise SystemExit
m = lambda a: sum(a) / len(a) if a else 0


def line(label, ts):
    if not ts:
        return
    net = sum(t["net"] for t in ts)
    gross = sum(t["pts"] * t["qty"] for t in ts)
    chg = sum(t["chg"] for t in ts)
    win = sum(1 for t in ts if t["net"] > 0) / len(ts) * 100
    gw = sum(1 for t in ts if t["pts"] > 0) / len(ts) * 100
    print(f"{label:28s} n {len(ts):4d}  net {net:10,.0f}  gross {gross:10,.0f}  charges {chg:8,.0f}  win(net) {win:4.0f}%  win(gross) {gw:4.0f}%  "
          f"avg ret {m([t['ret_pct'] for t in ts]):+.3f}%  avg hold {m([t.get('mins_held') or 0 for t in ts]):.1f}m")


print(f"\n== {len(T)} trades, {len({t['date'] for t in T})} days")
line("ALL", T)
print("\n== by day")
for d in sorted({t["date"] for t in T}):
    line(d, [t for t in T if t["date"] == d])
print("\n== by side")
for s in ("long", "short"):
    line(s, [t for t in T if t["side"] == s])
print("\n== by exit")
for c in sorted({t.get("exit_code") for t in T}, key=str):
    line(str(c), [t for t in T if t.get("exit_code") == c])
print("\n== by entry hour")
for h in sorted({t["tin"][:2] for t in T}):
    line(h + ":00", [t for t in T if t["tin"][:2] == h])

print("\n== the cost of crossing the spread and of charges, per trade")
sp = [t["f"].get("spread_pct") for t in T if t.get("f") and t["f"].get("spread_pct") is not None]
print(f"entry spread: avg {m(sp):.3f}% of price, trades with a live quote {len(sp)}/{len(T)}")
notional = [t["entry"] * t["qty"] for t in T]
print(f"avg notional {m(notional):,.0f}; avg charges {m([t['chg'] for t in T]):.1f} = {m([t['chg'] / (t['entry'] * t['qty']) * 100 for t in T]):.3f}% of notional")
print(f"avg MFE (best move for us) {m([t.get('mfe_pct') or 0 for t in T]):+.3f}%   avg MAE {m([t.get('mae_pct') or 0 for t in T]):+.3f}%")
print(f"trades whose MFE reached the target %: {sum(1 for t in T if (t.get('mfe_pct') or 0) >= float((t.get('settings') or {}).get('tgt', 1)))}")
print(f"immediate loss at entry (exit at bid vs entry at ask) is the spread: the trade starts {m(sp):.3f}% down before charges")
src = defaultdict(int)
for t in T:
    src[(t.get("f") or {}).get("src")] += 1
print("price source at entry:", dict(src))
print("\n== feature averages, winners vs losers (net)")
for k in ("rsi", "vwap_dist_pct", "ema_gap_pct", "spread_pct", "beta", "range_pct", "minute", "quote_age_s"):
    w = [t["f"][k] for t in T if t.get("f") and t["f"].get(k) is not None and t["net"] > 0]
    l = [t["f"][k] for t in T if t.get("f") and t["f"].get(k) is not None and t["net"] <= 0]
    print(f"  {k:15s} winners {m(w):9.3f} ({len(w)})   losers {m(l):9.3f} ({len(l)})")
print("\n== settings each trade was taken with (distinct)")
seen = defaultdict(int)
for t in T:
    s = t.get("settings") or {}
    seen[json.dumps({k: s.get(k) for k in ("budget", "sl", "tgt", "trig", "gap", "tbars", "maxspread", "vwapf", "rsif", "shorts")})] += 1
for k, v in seen.items():
    print(f"  {v:4d} trades: {k}")
print("\n== signals (taken and skipped) and what the price did over the next 15 minutes, in the trade's direction")
rows = [json.loads(d) for (d,) in db.execute("SELECT data FROM signals WHERE book=?", (BOOK,))]
by = defaultdict(list)
for r in rows:
    if r.get("ret15_pct") is None:
        continue
    k = 1 if r.get("dir") == "long" else -1
    by[(r.get("decision"), r.get("code"))].append((r["ret5_pct"] * k if r.get("ret5_pct") is not None else 0, r["ret15_pct"] * k,
                                                   (r.get("best15_pct") if k == 1 else -(r.get("worst15_pct") or 0)) or 0))
for key, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
    print(f"  {str(key):32s} n {len(v):5d}  +5m {m([x[0] for x in v]):+.3f}%  +15m {m([x[1] for x in v]):+.3f}%  best within 15m {m([x[2] for x in v]):+.3f}%")
print("\n== last 25 trades")
for t in T[-25:]:
    print(f"  {t['date']} {t['tin']}-{t['tout']} {t['sym']:12s} {t['side']:5s} {t['qty']:>6} @ {t['entry']:.2f} -> {t['exit']:.2f}  "
          f"{t['ret_pct']:+.2f}%  net {t['net']:8.0f}  chg {t['chg']:5.0f}  mfe {t.get('mfe_pct') or 0:+.2f}% | {t.get('out', '')[:70]}")

print("\n== first and last entry each day, and why entries stopped")
for d in sorted({t["date"] for t in T}):
    ts = [t for t in T if t["date"] == d]
    print(f"  {d}: {len(ts)} trades, first {ts[0]['tin']}, last {ts[-1]['tin']}")
    for t_, msg in db.execute("SELECT t, msg FROM decisions WHERE book=? AND date=? AND (msg LIKE '%cap%' OR msg LIKE '%loss limit%' OR msg LIKE '%switched%' "
                              "OR msg LIKE 'Session%' OR msg LIKE '%Paused%') AND kind != 'skip' ORDER BY id LIMIT 6", (BOOK, d)):
        print(f"     {t_} {msg[:200]}")
    codes = defaultdict(int)
    for (c,) in db.execute("SELECT json_extract(data,'$.data.code') FROM decisions WHERE book=? AND date=? AND kind='skip'", (BOOK, d)):
        codes[c] += 1
    print("     skips:", dict(sorted(codes.items(), key=lambda kv: -kv[1])))
