"""Read-only: can the server get split/bonus events from Yahoo for a few NSE stocks?"""
from usfeed import Yahoo
y = Yahoo()
for s in ("RELIANCE.NS", "IRFC.NS", "M&M.NS", "BAJAJ-AUTO.NS", "TCS.NS"):
    try:
        print(s, y.splits(s))
    except Exception as e:
        print(s, "ERROR", e)
