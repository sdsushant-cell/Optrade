"""Read-only: the latest builder backtests and whether each carries a portfolio curve and a Nifty line."""
import json, os, sqlite3, zlib
from pathlib import Path
d = Path(os.environ.get("DATA_DIR", "/data"))
db = sqlite3.connect(f"file:{d / 'optrade.db'}?mode=ro", uri=True)
for rid, at, name, tf, tested, n, res in db.execute("SELECT id, at, name, tf, tested_on, n, result FROM backtests ORDER BY id DESC LIMIT 12"):
    r = json.loads(zlib.decompress(res).decode())
    p = r.get("portfolio") or {}
    b = p.get("bench") or {}
    c, bc = p.get("curve") or [], b.get("curve") or []
    print(f"#{rid} {at} {name!r} tf={tf} n={n} on={tested!r}")
    print(f"   rotate={bool((r.get('spec') or {}).get('rotate'))} bars={(r.get('spec') or {}).get('bars')} portfolio={bool(p)} curve={len(c)} {c[:1]}..{c[-1:]} bench={len(bc)} {bc[:1]}..{bc[-1:]} keys={sorted(p)[:12]}")
nb = Path(d / "history.db")
if nb.exists():
    h = sqlite3.connect(f"file:{nb}?mode=ro", uri=True)
    print("NIFTY in history.db:", h.execute("SELECT s.sym, COUNT(*), MIN(c.t), MAX(c.t) FROM symbols s JOIN candles c ON c.sid=s.id AND c.iv=0 WHERE s.sym IN ('NIFTY','BANKNIFTY') GROUP BY s.sym").fetchall())
