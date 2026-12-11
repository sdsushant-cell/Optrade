"""Queue a price-history download (Nifty 500 + indices, daily, 1-hour and 15-minute) to start after the next Upstox login.
Writes DATA_DIR/history_job.json in the state the app's downloader resumes from; leaves a running or finished job alone."""
import datetime as dt
import json
import os
from pathlib import Path

root = Path(os.getenv("DATA_DIR", "/data"))
old = root / "history" / "job.json"            # an earlier layout, before history moved into history.db
if old.exists():
    old.unlink()
    print("removed", old)
p = root / "history_job.json"
cur = json.loads(p.read_text()) if p.exists() else {}
if cur.get("state") in ("running", "waiting"):
    print("a job is already", cur["state"], {k: cur.get(k) for k in ("market", "universe", "intervals", "i")})
else:
    job = {"market": "nse", "universe": "nifty500", "intervals": ["day", "60m", "15m"], "syms": [], "i": 0, "state": "waiting",
           "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "requests": 0, "rows": 0, "errors": [],
           "note": "Queued; starts after the Upstox login", "current": "", "eta_min": None}
    p.write_text(json.dumps(job))
    print("queued:", p)
