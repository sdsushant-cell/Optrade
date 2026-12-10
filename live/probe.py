"""Check that real orders can be placed, without any chance of a fill.

Run on the Fly machine (fly-power workflow, action order-probe). It:
1. shows the public IP the app's outgoing traffic comes from (should be the static egress IP);
2. checks today's saved Upstox token against the profile endpoint;
3. places a LIMIT BUY of 1 lot of the ATM call (Nifty, or PROBE_SYM such as SENSEX) at 0.05, far below the market: the exchange either rejects it
   as outside the price band or it rests unfilled, and it is cancelled straight away;
4. prints what Upstox answered at each step. An IP problem shows up as an error from the place call itself.
"""
from __future__ import annotations

import os
import sys
import time
import urllib.request

from broker import BrokerError, Upstox
from upstox import API, Rest, cached_token
from universe import load_universe


def main() -> int:
    ip = urllib.request.urlopen("https://api.ipify.org", timeout=10).read().decode()
    print(f"outbound IP: {ip}")
    token = cached_token()
    if not token:
        print("NO TOKEN: nobody has logged in to Upstox today. Press 'Log in with Upstox' on the dashboard, then run this again.")
        return 2
    rest = Rest(token)
    try:
        rest.get("/v2/user/profile")
        print("token: valid (profile read OK)")
    except Exception as e:
        print(f"token: REJECTED ({e}). Log in again from the dashboard.")
        return 2
    sym = os.getenv("PROBE_SYM", "NIFTY").upper()
    u = load_universe()[sym]
    spot = rest.get("/v2/market-quote/ltp?instrument_key=" + u.spot_key.replace("|", "%7C").replace(" ", "%20"))["data"]
    ltp = float(next(iter(spot.values()))["last_price"])
    strikes = sorted({k for k, t in u.chain if t == "CE"})
    k = min(strikes, key=lambda s: abs(s - ltp))
    key = u.chain[(k, "CE")]
    print(f"{sym} {ltp:.2f}; probe contract: {k:g} CE {key}, lot {u.lot}")
    api = Upstox(token)
    try:
        oid = api.place(key, "BUY", u.lot, "LIMIT", 0.05)
    except BrokerError as e:
        print(f"PLACE REFUSED by Upstox: {e}")
        print("RESULT: orders can NOT be placed from this app yet (see the message above).")
        return 1
    print(f"PLACE ACCEPTED by Upstox: order id {oid}")
    d = {}
    for _ in range(6):
        time.sleep(0.5)
        try:
            d = api.details(oid)
        except BrokerError as e:
            print(f"details: {e}")
            continue
        if (d.get("status") or "").lower() in ("rejected", "cancelled", "complete", "open"):
            break
    st = (d.get("status") or "").lower()
    print(f"order status: {st or 'unknown'}; exchange/broker message: {d.get('status_message') or '-'}")
    if st not in ("rejected", "cancelled", "complete"):
        try:
            api.cancel(oid)
            time.sleep(1)
            d = api.details(oid)
            print(f"cancelled: status now {d.get('status')}")
        except BrokerError as e:
            print(f"CANCEL FAILED: {e}. Cancel order {oid} in the Upstox app.")
            return 1
    if st == "complete":
        print("WARNING: the probe filled at 0.05; the position is in the account.")
    print("RESULT: Upstox accepted an order from this app's static IP. Real orders can be placed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
