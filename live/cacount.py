"""Lab: summary of stored splits/bonus events (read only)."""
import os, sqlite3, json, collections
db = sqlite3.connect(f"file:{os.environ.get('DATA_DIR', '/data')}/history.db?mode=ro", uri=True)
rows = db.execute("SELECT s.sym, a.d, a.ratio, a.source, a.status, a.user FROM actions a JOIN symbols s ON s.id=a.sid ORDER BY a.d DESC").fetchall()
print("by source/status:", sorted(collections.Counter((r[3], r[4]) for r in rows).items()))
for r in rows:
    if r[4] in ("possible", "applied"):
        print(" ", *r)
p = f"{os.environ.get('DATA_DIR', '/data')}/actions_job.json"
print("job rules:", json.load(open(p)).get("rules") if os.path.exists(p) else None)
