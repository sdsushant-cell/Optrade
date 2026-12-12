"""Read-only: call Upstox's corporate actions endpoint for a few stocks with today's saved token and print the raw answer,
to learn its exact format before using it for split and bonus adjustment."""
import json
from upstox import Rest, cached_token
t = cached_token()
if not t:
    raise SystemExit("no saved Upstox token today; log in from the dashboard first")
r = Rest(t)
for sym, isin in (("RELIANCE", "INE002A01018"), ("IRFC", "INE053F01010"), ("TCS", "INE467B01029"), ("M&M", "INE101A01026"), ("BAJFINANCE", "INE296A01032")):
    try:
        j = r.get(f"/v2/fundamentals/{isin}/corporate-actions")
        d = j.get("data")
        print(f"== {sym} status={j.get('status')} type={type(d).__name__} n={len(d) if hasattr(d, '__len__') else '-'}")
        print(json.dumps(d, default=str)[:3000])
    except Exception as e:
        resp = getattr(e, "response", None)
        print(f"== {sym} ERROR {e} {resp.text[:300] if resp is not None else ''}")
