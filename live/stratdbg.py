"""Read-only debug of the strategy lab's first-half numbers on 15 NSE stocks."""
import os
os.environ["LIMIT"] = "15"; os.environ["NOHOURLY"] = "1"
import stratlab as L
d, h, idx, _ = L.load_in()
s = next(iter(d.values()))
print("one stock:", s.index[:3].tolist(), s.index[-2:].tolist(), len(s))
W = {f: L.wide(d, f) for f in "ohlcv"}
c = W["c"]
print("wide rows", len(c), "first", c.index[:4].tolist())
print("non-NaN per year:", c.notna().sum(axis=1).groupby(c.index.year).mean().round(1).to_dict())
S = L.daily_strategies(W)
tr, eq = L.simulate(W, S["Turtle 55/20 breakout"], 252)
print("eq samples:", eq.iloc[::300].round(3).to_dict())
mid = eq.index[len(eq) // 2]
print("mid", mid, L.stats(eq[:mid], 252), L.stats(eq[mid:], 252))
