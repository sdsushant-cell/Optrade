"""Read-only: how far back Upstox daily candles go for a few stocks and the Nifty 50."""
import datetime as dt
from urllib.parse import quote
from upstox import Rest, cached_token
from swing import nifty200
from pathlib import Path
import os
r = Rest(cached_token())
uni = {u["sym"]: u for u in nifty200(Path(os.getenv("DATA_DIR", "/data")) / "nifty200.csv")[0]}
for sym, key in [("NIFTY", "NSE_INDEX|Nifty 50")] + [(s, uni[s]["key"]) for s in ("RELIANCE", "HDFCBANK", "TCS") if s in uni]:
    for a, b in ((dt.date(2015, 1, 1), dt.date(2020, 12, 31)), (dt.date(2018, 1, 1), dt.date(2018, 12, 31)), (dt.date(2021, 1, 1), dt.date(2026, 12, 10))):
        try:
            c = r.get(f"/v3/historical-candle/{quote(key, safe='')}/days/1/{b}/{a}")["data"]["candles"]
            print(sym, a, b, len(c), c[-1][0] if c else "-", c[0][0] if c else "-")
        except Exception as e:
            print(sym, a, b, "ERR", e)
