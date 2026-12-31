"""Read-only check of Upstox's expired-contracts data (Upstox Plus): which past expiries are kept, and how far back
each contract's candles go. Only GET requests; the token is read from today's login and never printed."""
import datetime as dt
import json
import sys
import time
from urllib.parse import quote

import requests

from upstox import cached_token

BASE = "https://api.upstox.com"
UNDS = {"NIFTY": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank", "SENSEX": "BSE_INDEX|SENSEX",
        "RELIANCE": "NSE_EQ|INE002A01018"}


def main():
    tok = cached_token()
    if not tok:
        print("No Upstox login today: log in on the dashboard, then run this again.")
        return 1
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}", "Accept": "application/json"})

    def get(path):
        time.sleep(0.3)
        r = s.get(BASE + path, timeout=30)
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code != 200:
            errs = j.get("errors") or [{}]
            return None, f"HTTP {r.status_code} {errs[0].get('errorCode', '')} {errs[0].get('message', '')}".strip()
        return j.get("data"), None

    today = dt.date.today()
    for name, key in UNDS.items():
        ex, err = get(f"/v2/expired-instruments/expiries?instrument_key={quote(key, safe='')}")
        if err:
            print(f"{name}: expiries -> {err}")
            continue
        ex = sorted(ex or [])
        print(f"{name}: {len(ex)} expired expiries kept, oldest {ex[0] if ex else '-'}, newest {ex[-1] if ex else '-'}"
              + (f" (oldest is {(today - dt.date.fromisoformat(ex[0])).days} days ago)" if ex else ""))
        if not ex or name not in ("NIFTY", "SENSEX", "RELIANCE"):
            continue
        for e in (ex[0], ex[-1]):
            oc, err = get(f"/v2/expired-instruments/option/contract?instrument_key={quote(key, safe='')}&expiry_date={e}")
            if err or not oc:
                print(f"  {e} options -> {err or 'none'}")
                continue
            fc, _ = get(f"/v2/expired-instruments/future/contract?instrument_key={quote(key, safe='')}&expiry_date={e}")
            oc.sort(key=lambda c: c.get("strike_price") or 0)
            c = oc[len(oc) // 2]
            ik = c.get("instrument_key", "")
            print(f"  expiry {e}: {len(oc)} option contracts, {len(fc or [])} futures; sample {c.get('trading_symbol')} key {ik}")
            exp = dt.date.fromisoformat(e)
            for iv, back in (("day", 365), ("30minute", 365), ("1minute", 31)):
                frm = exp - dt.timedelta(days=back)
                d, err = get(f"/v2/expired-instruments/historical-candle/{quote(ik, safe='')}/{iv}/{e}/{frm.isoformat()}")
                cs = (d or {}).get("candles") or []
                if err:
                    print(f"    {iv}: {err}")
                else:
                    ts = sorted(x[0] for x in cs)
                    print(f"    {iv}: {len(cs)} candles" + (f", {ts[0][:16]} to {ts[-1][:16]}" if ts else "") + (f"  e.g. {json.dumps(cs[0])}" if cs and iv == "day" else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
