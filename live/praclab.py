"""Lab: the practice screen's data paths against the real Upstox (read only, no orders)."""
import os, sys, time, datetime as dt
from pathlib import Path
import practice as pr, datastore
from upstox import Rest, cached_token
DATA = Path(os.environ.get("DATA_DIR", "/data"))
tok = cached_token()
rest = Rest(tok) if tok else None
print("logged in:", bool(rest))
I = pr.Instruments(DATA); I.ensure()
for _ in range(240):
    if I.state != "loading": break
    time.sleep(1)
print("instruments:", I.state, I.note)
for q in ("reliance", "nifty", "banknifty fut", "sensex", "nifty 24000 ce"):
    j = I.search(q); print(q, "->", [(x["label"], x["kind"], x["key"]) for x in j["items"][:4]], "more", j.get("more"))
C = pr.Candles(datastore.Store(DATA), lambda: rest)
today = dt.datetime.now(pr.IST).date()
opt = next((x for x in I.search("nifty ce", {"option"})["items"]), None)
tests = [("NSE_EQ|INE002A01018", "day", 730), ("NSE_EQ|INE002A01018", "5m", 20), ("NSE_INDEX|Nifty 50", "week", 3650), ("BSE_INDEX|SENSEX", "1h", 90)]
if opt: tests.append((opt["key"], "15m", 30))
for key, tf, days in tests:
    try:
        t = time.time(); rows, src = C.get(key, tf, today - dt.timedelta(days=days), today)
        print(key, tf, len(rows), rows[0][0] if rows else None, rows[-1][0] if rows else None, src, f"{time.time()-t:.1f}s")
        if key.startswith("NSE_EQ") and tf == "day" and len(rows) > 60:
            r = pr.analyze(rows, tf, [{"time": rows[i][0], "side": "buy"} for i in (60, 200, 340, 480)], "RELIANCE")
            print("  analyze:", r["description"][:200])
    except Exception as e:
        print(key, tf, "ERROR", e)
