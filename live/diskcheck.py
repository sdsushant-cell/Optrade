"""Read-only: size and free space of the data volume, and the biggest files on it."""
import os
import shutil
from pathlib import Path

root = Path(os.getenv("DATA_DIR", "/data"))
u = shutil.disk_usage(root)
print(f"volume {root}: total {u.total / 1e9:.2f} GB, used {u.used / 1e9:.2f} GB, free {u.free / 1e9:.2f} GB")
files = sorted((p for p in root.rglob("*") if p.is_file()), key=lambda p: -p.stat().st_size)[:12]
for p in files:
    print(f"  {p.stat().st_size / 1e6:9.1f} MB  {p}")
import json
j = root / "history_job.json"
if j.exists():
    x = json.loads(j.read_text())
    print("history job:", {k: x.get(k) for k in ("state", "market", "i", "requests", "rows", "note", "current")}, "steps", len(x.get("syms") or []) * len(x.get("intervals") or []))
    print("errors:", (x.get("errors") or [])[-5:])
print("data.html in image:", Path("/app/data.html").exists())
