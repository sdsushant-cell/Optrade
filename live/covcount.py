"""Lab: NSE history coverage per interval (read only)."""
import os, sqlite3, json
db = sqlite3.connect(f"file:{os.environ.get('DATA_DIR', '/data')}/history.db?mode=ro", uri=True)
for iv, name in ((0, "day"), (2, "15m"), (1, "60m")):
    n, rows = db.execute("SELECT count(*), sum(c.rows) FROM coverage c JOIN symbols s ON s.id=c.sid WHERE s.market='nse' AND c.iv=? AND c.rows>0", (iv,)).fetchone()
    print(name, "stocks", n, "candles", rows)
print("nse symbols", db.execute("SELECT count(*) FROM symbols WHERE market='nse'").fetchone()[0])
p = f"{os.environ.get('DATA_DIR', '/data')}/history_job.json"
if os.path.exists(p):
    j = json.load(open(p)); print("last job:", {k: j.get(k) for k in ("universe", "intervals", "state", "i", "requests", "note", "started")}, "stocks", len(j.get("syms") or []))
st = os.statvfs(os.environ.get('DATA_DIR', '/data')); print("disk free GB", round(st.f_bavail * st.f_frsize / 1e9, 2), "db GB", round(os.path.getsize(f"{os.environ.get('DATA_DIR', '/data')}/history.db") / 1e9, 2))
