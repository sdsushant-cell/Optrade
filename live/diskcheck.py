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
