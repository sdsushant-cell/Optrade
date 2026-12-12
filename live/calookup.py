"""Run the Upstox splits/bonus lookup now, for every NSE stock in history.db, and print what it found.
Writes the events to history.db (the app's own table); restart the app afterwards so it re-reads them."""
import collections, json, os, time
from pathlib import Path
import datastore as ds
from upstox import Rest, cached_token

DATA = Path(os.environ.get("DATA_DIR", "/data"))
t = cached_token()
if not t:
    raise SystemExit("no saved Upstox token today; log in from the dashboard first")
st = ds.Store(DATA)
dl = ds.Downloader(st, DATA)
dl.rest = Rest(t)
dl.gap = 0.6
raw = []
orig = dl._corp
def corp(isin):
    d = orig(isin)
    for a in d or []:
        if isinstance(a, dict) and str(a.get("name", "")).lower() != "dividend":
            raw.append(a)
    return d
dl._corp = corp
syms = dl.nse_stocks()
dl.ajob = {"syms": syms, "i": 0, "errors": [], "state": "running", "kind": "lab", "started": time.strftime("%Y-%m-%d %H:%M"), "note": ""}
t0 = time.time()
dl._actions_run()
print(f"lookup: {dl.ajob.get('state')} {dl.ajob.get('note')}; {dl.ajob.get('i')} of {len(syms)} stocks in {time.time() - t0:.0f}s; errors {len(dl.ajob.get('errors', []))}")
for e in dl.ajob.get("errors", [])[:10]:
    print("  error:", e)
print("\nnon-dividend records Upstox returned:", len(raw), collections.Counter(a.get("name") for a in raw).most_common())
for a in raw[:8]:
    print("  raw:", json.dumps(a)[:600])
acts = st.actions("nse")
print("\nall events by source/status:", collections.Counter((e["source"], e["status"] if not e["user"] else "user-" + e["user"]) for e in acts).most_common())
def show(title, rows):
    print(f"\n{title} ({len(rows)})")
    for e in rows[:60]:
        print(f"  {e['sym']:<12} {e['date']}  {e['label']:<6} {e['source']:<8} {e['status']:<11} {e['note']}")
show("UPSTOX, APPLIED", [e for e in acts if e["source"] == "upstox" and e["status"] == "applied"])
show("UPSTOX, UPCOMING", [e for e in acts if e["status"] == "upcoming"])
show("UPSTOX, NOT APPLIED", [e for e in acts if e["source"] == "upstox" and e["status"] == "unconfirmed"])
show("FOUND IN PRICES, APPLIED (older events)", [e for e in acts if e["source"] == "detected" and e["status"] == "applied"])
show("POSSIBLE, TO CHECK", [e for e in acts if e["status"] == "possible"])
