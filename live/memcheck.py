"""Read-only: memory of the machine and of the app process (current and peak)."""
from pathlib import Path

for f in ("/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"):
    p = Path(f)
    if p.exists():
        v = p.read_text().strip()
        print(f, v if not v.isdigit() else f"{int(v) / 1e6:.0f} MB")
mi = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines())
print("MemTotal", mi["MemTotal"].strip(), "MemAvailable", mi["MemAvailable"].strip())
for d in Path("/proc").iterdir():
    if d.name.isdigit():
        try:
            st = dict(l.split(":", 1) for l in (d / "status").read_text().splitlines() if ":" in l)
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode()[:80]
            if "VmHWM" in st and int(st["VmRSS"].split()[0]) > 20000:
                print(d.name, "rss", st["VmRSS"].strip(), "peak", st["VmHWM"].strip(), cmd)
        except Exception:
            pass
