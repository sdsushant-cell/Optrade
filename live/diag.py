"""Read-only: why did today's paper trades (not) become real orders? Run on the Fly machine (fly-power action real-diag)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DATA = Path(os.getenv("DATA_DIR", "/data"))
day = os.getenv("DAY") or dt.datetime.now(IST).date().isoformat()
db = sqlite3.connect(f"file:{DATA / 'optrade.db'}?mode=ro", uri=True)

print(f"== {day}")
for name in ("real.json", "paper.json"):
    p = DATA / name
    print(f"{name}: {p.read_text() if p.exists() else '(none)'}")

print("\n== paper trades (options)")
for (d,) in db.execute("SELECT data FROM trades WHERE book='opt' AND date=? ORDER BY n", (day,)):
    t = json.loads(d)
    print(f"#{t['n']} {t['sym']} ({t.get('kind')}) {t.get('k')} {t.get('type')} {t['tin']}->{t['tout']} qty {t['qty']} "
          f"{t['entry']:.2f}->{t['exit']:.2f} net {t['net']:.2f} | {t.get('out', '')[:80]}")

print("\n== real trades")
for (d,) in db.execute("SELECT data FROM trades WHERE book='real' AND date=? ORDER BY n", (day,)):
    print(json.loads(d))

print("\n== real-order and switch messages")
for t, sym, msg, data in db.execute(
        "SELECT t, sym, msg, data FROM decisions WHERE book='opt' AND date=? AND (data LIKE '%REAL%' OR msg LIKE '%eal order%' "
        "OR msg LIKE 'Paper trading switched%' OR msg LIKE 'Paused%' OR msg LIKE 'Resumed%' OR msg LIKE 'Connected to Upstox%') ORDER BY id", (day,)):
    b = json.loads(data).get("b", "")
    print(f"{t} {sym} {b} {msg[:220]}")

print("\n== BUY entries (paper)")
for t, sym, data in db.execute("SELECT t, sym, data FROM decisions WHERE book='opt' AND date=? AND kind='buy' ORDER BY id", (day,)):
    print(f"{t} {sym} {json.loads(data).get('b', '')}")

print("\n== paper settings (options)")
for name in ("settings.json",):
    p = DATA / name
    print(p.read_text() if p.exists() else "(none)")

print("\n== paper signals by decision and reason code")
for dec, code, n in db.execute(
        "SELECT decision, json_extract(data,'$.code'), count(*) FROM signals WHERE book='opt' AND date=? GROUP BY 1,2 ORDER BY 3 DESC", (day,)):
    print(f"{dec} {code}: {n}")
print("\n== skips caused by paper limits (budget, trade cap, max open, loss limit)")
for t, sym, msg in db.execute(
        "SELECT t, sym, msg FROM decisions WHERE book='opt' AND date=? AND kind='skip' AND json_extract(data,'$.code') IN "
        "('budget','trade_cap','max_open','loss_limit') ORDER BY id", (day,)):
    print(f"{t} {sym} {msg[:200]}")
