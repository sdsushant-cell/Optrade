"""Read-only strategy lab: published swing and hourly strategies, tested on NSE and US stocks.

Run on the Fly machine (fly-power action strat-lab, MARKET=in|us). Nothing is ordered. Data:
  NSE  the Nifty 200 (current list), daily candles from 2015 via Upstox; hourly from Jan 2024 for the first 100
  US   the liquid US list in usfeed.UNIVERSE, 10 years daily and 2 years hourly via Yahoo
Every strategy is long-only. Signals are judged at a bar's close and filled at that close (the published rules work that way).
Costs a round trip: NSE delivery 0.30% (STT 0.1% each side, charges, slippage), US 0.10% (spread and slippage).
Two views of each strategy:
  trades     every signal on every stock, one position per stock at a time: average net % per trade, win rate, profit factor
  portfolio  10 equal slots of 10%; when more stocks signal than slots are free, the strategy's own ranking picks;
             daily equity gives CAGR, max drawdown and Sharpe, next to buy-and-hold of the index over the same dates
The current constituent lists carry survivorship bias (today's winners are in them), which flatters every long strategy.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd

DATA = Path(os.getenv("DATA_DIR", "/data"))
MARKET = os.getenv("MARKET", "in")
COST = {"in": 0.30, "us": 0.10}[MARKET]
SLOTS = 10
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


# ---------- data ----------
def load_in():
    from swing import nifty200
    from upstox import Rest, cached_token
    tok = cached_token()
    if not tok:
        raise SystemExit("NO TOKEN: log in with Upstox on the dashboard today, then run this again.")
    rest = Rest(tok)
    got = nifty200(DATA / "nifty200.csv")
    if not got:
        raise SystemExit("no Nifty 200 list")
    uni = got[0]
    today = dt.date.today()
    daily, hourly = {}, {}

    def get(key, unit, n, a, b):
        try:
            j = rest.get(f"/v3/historical-candle/{quote(key, safe='')}/{unit}/{n}/{b.isoformat()}/{a.isoformat()}")
            return j.get("data", {}).get("candles", [])
        except Exception as e:
            print(f"  {key} {unit} {a}: {e}")
            return []

    uni = uni[:int(os.getenv("LIMIT", "100000"))]
    for i, u in enumerate(uni):
        rows = get(u["key"], "days", 1, dt.date(2015, 1, 1), dt.date(2020, 12, 31)) + get(u["key"], "days", 1, dt.date(2021, 1, 1), today)
        time.sleep(0.2)
        if rows:
            daily[u["sym"]] = adjust_splits(day_frame(frame(rows)))
        if i < 100 and not os.getenv("NOHOURLY"):
            hr = []
            a = dt.date(2024, 1, 1)
            while a < today:
                b = min(a + dt.timedelta(days=88), today)
                hr += get(u["key"], "hours", 1, a, b)
                a = b + dt.timedelta(days=1)
                time.sleep(0.15)
            if hr:
                hourly[u["sym"]] = adjust_splits(frame(hr))
    idx = day_frame(frame(get("NSE_INDEX|Nifty 50", "days", 1, dt.date(2015, 1, 1), dt.date(2020, 12, 31)) + get("NSE_INDEX|Nifty 50", "days", 1, dt.date(2021, 1, 1), today)))
    return daily, hourly, idx, "Nifty 50"


def frame(rows) -> pd.DataFrame:
    df = pd.DataFrame([r[:6] for r in rows], columns=["t", "o", "h", "l", "c", "v"])
    df["t"] = pd.to_datetime(df["t"]).dt.tz_localize(None) if pd.to_datetime(df["t"]).dt.tz is None else pd.to_datetime(df["t"]).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return df.drop_duplicates("t").sort_values("t").set_index("t").astype(float)


def adjust_splits(df: pd.DataFrame) -> pd.DataFrame:
    """Back-adjust splits and bonus issues: an overnight move beyond 35% (outside NSE's 20% price bands) is taken as a
    corporate action, and every earlier price is scaled by close-before / open-after."""
    df = df.astype(float)
    c, o = df["c"].to_numpy(), df["o"].to_numpy()
    for i in range(1, len(df)):
        if not (c[i - 1] > 0 and o[i] > 0):
            continue
        k = c[i - 1] / o[i]
        if k > 1 / 0.65 or k < 0.6:
            for f in "ohlc":
                df.iloc[:i, df.columns.get_loc(f)] /= k
            df.iloc[:i, df.columns.get_loc("v")] *= k
            c, o = df["c"].to_numpy(), df["o"].to_numpy()
    return df


def day_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Daily candles keyed by date alone (Upstox stamps some sessions 09:15 instead of midnight)."""
    df = df.copy()
    df.index = df.index.normalize()
    return df[~df.index.duplicated(keep="last")]


def load_us():
    from usfeed import UNIVERSE, Yahoo
    y = Yahoo()

    def yf(sym, rng, iv):
        try:
            r = y.chart(sym, rng, iv)
        except Exception as e:
            print(f"  {sym} {iv}: {e}")
            return None
        ts = r.get("timestamp") or []
        q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
        if not ts or not q.get("close"):
            return None
        df = pd.DataFrame({"o": q["open"], "h": q["high"], "l": q["low"], "c": q["close"], "v": q["volume"]},
                          index=pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York").tz_localize(None))
        if iv == "1d":
            df.index = df.index.normalize()
            adj = ((r.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose")
            if adj:                                     # split and dividend adjusted
                k = pd.Series(adj, index=df.index) / df["c"]
                for f in "ohlc":
                    df[f] = df[f] * k
        return df.dropna(subset=["c"]).astype(float)

    daily, hourly = {}, {}
    for sym in UNIVERSE:
        d = yf(sym, "10y", "1d")
        if d is not None and len(d) > 300:
            daily[sym] = d
        h = yf(sym, "730d", "60m")
        if h is not None and len(h) > 300:
            hourly[sym] = adjust_splits(h)
    return daily, hourly, yf("SPY", "10y", "1d"), "SPY"


# ---------- indicators on wide frames (dates x stocks) ----------
def wide(data: dict, f: str) -> pd.DataFrame:
    return pd.DataFrame({s: d[f] for s, d in data.items()}).sort_index()


def rsi(c: pd.DataFrame, n: int) -> pd.DataFrame:
    ch = c.diff()
    g = ch.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    l = (-ch.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + g / l.replace(0, np.nan))


def atr(h, l, c, n=20):
    pc = c.shift(1)
    tr = np.maximum(h - l, np.maximum((h - pc).abs(), (l - pc).abs()))
    return tr.rolling(n).mean()


def slope_r2(c: pd.DataFrame, n=90) -> pd.DataFrame:
    """Clenow: annualized exponential regression slope of the last n closes, times R^2."""
    lc = np.log(c)
    x = np.arange(n, dtype=float)
    xm, xv = x.mean(), ((x - x.mean()) ** 2).sum()
    out = pd.DataFrame(np.nan, index=c.index, columns=c.columns)
    arr = lc.to_numpy()
    for i in range(n - 1, len(arr)):
        y = arr[i - n + 1:i + 1]
        ok = ~np.isnan(y).any(axis=0)
        if not ok.any():
            continue
        yy = y[:, ok]
        ym = yy.mean(axis=0)
        b = ((x - xm)[:, None] * (yy - ym)).sum(axis=0) / xv
        fit = ym + b * (x - xm)[:, None]
        ss = ((yy - ym) ** 2).sum(axis=0)
        r2 = 1 - ((yy - fit) ** 2).sum(axis=0) / np.where(ss == 0, np.nan, ss)
        row = np.full(arr.shape[1], np.nan)
        row[ok] = ((np.exp(b) ** 252) - 1) * r2
        out.iloc[i] = row
    return out


# ---------- strategies ----------
def daily_strategies(W):
    o, h, l, c, v = W["o"], W["h"], W["l"], W["c"], W["v"]
    s5, s50, s100, s150, s200 = (c.rolling(n).mean() for n in (5, 50, 100, 150, 200))
    r2 = rsi(c, 2)
    ibs = (c - l) / (h - l).replace(0, np.nan)
    a20 = atr(h, l, c, 20)
    up = c > s200
    hi52, lo52 = h.rolling(252).max(), l.rolling(252).min()
    rng = h - l
    S = {}
    S["RSI(2) pullback (Connors)"] = dict(entry=up & (r2 < 10), exit=c > s5, rank=r2, max_bars=10,
                                          src="Connors & Alvarez, Short Term Trading Strategies That Work")
    S["Cumulative RSI(2)"] = dict(entry=up & ((r2 + r2.shift(1)) < 35), exit=r2 > 65, rank=r2 + r2.shift(1), max_bars=10, src="Connors, cumulative RSI")
    S["Double 7s"] = dict(entry=up & (c <= c.rolling(7).min()), exit=c >= c.rolling(7).max(), rank=r2, max_bars=15, src="Connors, Double 7s")
    S["IBS < 0.2 in uptrend"] = dict(entry=up & (ibs < 0.2) & (c < c.shift(1)), exit=(c > h.shift(1)) | (ibs > 0.8), rank=ibs, max_bars=5,
                                     src="Internal Bar Strength mean reversion (Pagonidis; Quantified Strategies)")
    S["3 lower lows (Connors)"] = dict(entry=up & (l < l.shift(1)) & (l.shift(1) < l.shift(2)) & (l.shift(2) < l.shift(3)) & (c < s5),
                                       exit=c > s5, rank=r2, max_bars=10, src="Connors, 3 lower highs/lows")
    S["Turtle 55/20 breakout"] = dict(entry=c > h.shift(1).rolling(55).max(), exit=c < l.shift(1).rolling(20).min(), rank=-(c / c.shift(126)),
                                      stop_atr=(a20, 2.0), max_bars=250, src="Turtle traders / Donchian")
    trend = (c > s50) & (s50 > s150) & (s150 > s200) & (s200 > s200.shift(20)) & (c >= 1.3 * lo52) & (c >= 0.75 * hi52)
    S["Minervini trend-template breakout"] = dict(entry=trend & (c > h.shift(1).rolling(20).max()) & (v > 1.5 * v.shift(1).rolling(50).mean()),
                                                  exit=c < s50, rank=-(c / c.shift(126)), stop_pct=8.0, max_bars=250,
                                                  src="Minervini, Trade Like a Stock Market Wizard (template only, no VCP)")
    nr7 = rng <= rng.rolling(7).min()
    S["NR7 breakout"] = dict(entry=up & nr7.shift(1).fillna(False).astype(bool) & (c > h.shift(1)), exit=pd.DataFrame(False, index=c.index, columns=c.columns),
                             rank=rng / c, stop_low=l.shift(1), max_bars=5, src="Crabel, Day Trading with Short Term Price Patterns")
    prior_hi = h.shift(1).rolling(252).max()
    S["52-week high breakout"] = dict(entry=(c > prior_hi) & (c.shift(1) <= prior_hi.shift(1)) & up, exit=c < s50, rank=-(c / c.shift(252)), stop_pct=10.0,
                                      max_bars=250, src="George & Hwang (2004), 52-week high momentum")
    return S


def hourly_strategies(W):
    o, h, l, c = W["o"], W["h"], W["l"], W["c"]
    s5, s200 = c.rolling(5).mean(), c.rolling(200).mean()
    r2 = rsi(c, 2)
    e20, e50 = c.ewm(span=20, adjust=False).mean(), c.ewm(span=50, adjust=False).mean()
    up = c > s200
    S = {}
    S["1h RSI(2) pullback"] = dict(entry=up & (r2 < 10), exit=c > s5, rank=r2, max_bars=35, src="Connors RSI(2) on hourly bars")
    S["1h 20-bar breakout"] = dict(entry=up & (c > h.shift(1).rolling(20).max()), exit=c < l.shift(1).rolling(10).min(), rank=-(c / c.shift(35)),
                                   max_bars=70, src="Donchian on hourly bars")
    S["1h EMA 20/50 cross"] = dict(entry=up & (e20 > e50) & (e20.shift(1) <= e50.shift(1)), exit=e20 < e50, rank=-(c / c.shift(35)), max_bars=140,
                                   src="moving-average crossover, hourly")
    return S


# ---------- simulation ----------
def simulate(W, st, bars_per_year):
    """Returns (trade list, equity Series). Trades: every signal on every stock (one at a time per stock).
    Equity: SLOTS equal slots chosen by rank."""
    c, l = W["c"], W["l"]
    C = c.to_numpy()
    L = l.to_numpy()
    E = st["entry"].reindex_like(c).fillna(False).to_numpy(dtype=bool)
    X = st["exit"].reindex_like(c).fillna(False).to_numpy(dtype=bool)
    R = st["rank"].reindex_like(c).to_numpy(dtype=float)
    A = st["stop_atr"][0].reindex_like(c).to_numpy() if st.get("stop_atr") else None
    SL = st["stop_low"].reindex_like(c).to_numpy() if st.get("stop_low") is not None else None
    T, N = C.shape
    maxb = st.get("max_bars", 10)

    def stop_for(i, j):
        if A is not None and A[i, j] == A[i, j]:
            return C[i, j] - st["stop_atr"][1] * A[i, j]
        if st.get("stop_pct"):
            return C[i, j] * (1 - st["stop_pct"] / 100)
        if SL is not None and SL[i, j] == SL[i, j]:
            return SL[i, j]
        return -np.inf

    def check_exit(p, i, j):
        """(exit?, price) on bar i for a position p entered on bar p['i']."""
        if L[i, j] <= p["stop"]:
            return True, min(p["stop"], C[i, j]) if C[i, j] == C[i, j] else p["stop"]
        if X[i, j] or i - p["i"] >= maxb:
            return True, C[i, j]
        return False, None

    # trade-level: every stock independently
    trades = []
    for j in range(N):
        p = None
        for i in range(T):
            if C[i, j] != C[i, j]:
                continue
            if p:
                ex, px = check_exit(p, i, j)
                if ex:
                    trades.append((px / p["e"] - 1) * 100 - COST)
                    p = None
                continue
            if E[i, j]:
                p = {"i": i, "e": C[i, j], "stop": stop_for(i, j)}
    # portfolio
    cash, eq = 1.0, np.zeros(T)
    held = {}
    for i in range(T):
        for j in list(held):
            p = held[j]
            if C[i, j] != C[i, j]:
                continue
            ex, px = check_exit(p, i, j)
            if ex:
                cash += p["amt"] * px / p["e"] * (1 - COST / 200)
                del held[j]
        free = SLOTS - len(held)
        if free > 0:
            cand = [j for j in np.where(E[i])[0] if j not in held and C[i, j] == C[i, j]]
            cand.sort(key=lambda j: R[i, j] if R[i, j] == R[i, j] else 1e9)
            value = cash + sum(p["amt"] * C[i, j] / p["e"] for j, p in held.items() if C[i, j] == C[i, j])
            for j in cand[:free]:
                amt = min(value / SLOTS, cash)
                if amt <= 0:
                    break
                cash -= amt
                held[j] = {"i": i, "e": C[i, j] * (1 + COST / 200), "amt": amt, "stop": stop_for(i, j)}
        last = {j: p["amt"] * (C[i, j] if C[i, j] == C[i, j] else p.get("lastpx", p["e"])) / p["e"] for j, p in held.items()}
        for j, p in held.items():
            if C[i, j] == C[i, j]:
                p["lastpx"] = C[i, j]
        eq[i] = cash + sum(last.values())
    return np.array(trades), pd.Series(eq, index=c.index)


def rebalance_portfolio(W, idx_c, kind):
    """Clenow-style and 12-1 momentum, and weekly reversal: hold the top names, rebalanced on a schedule."""
    c = W["c"]
    s100, s200 = c.rolling(100).mean(), c.rolling(200).mean()
    reg = idx_c.reindex(c.index).ffill()
    regime = reg > reg.rolling(200).mean()
    if kind == "clenow":
        score = slope_r2(c, 90)
        gap = (c.pct_change().abs().rolling(90).max() < 0.15)
        ok = (c > s100) & gap
        days = c.index.to_series().dt.day_of_week == 2          # Wednesdays
        top = 20
    elif kind == "mom12":
        score = c.shift(21) / c.shift(252) - 1
        ok = c > s200
        days = c.index.to_series().dt.month != c.index.to_series().shift(-1).dt.month    # month ends
        top = 20
    else:                                                    # weekly reversal: last week's biggest losers in an uptrend
        score = -(c / c.shift(5) - 1)
        ok = c > s200
        days = c.index.to_series().dt.day_of_week == 4          # Fridays
        top = 10
    C = c.ffill().to_numpy()                                 # a day without a print is valued at the last price, not zero
    cash, hold, eq = 1.0, {}, np.zeros(len(c))
    for i in range(len(c)):
        val = cash + sum(n * C[i, j] for j, n in hold.items() if C[i, j] == C[i, j])
        if days.iloc[i] and i > 260:
            sc = score.iloc[i].where(ok.iloc[i]).dropna().sort_values(ascending=False)
            want = [c.columns.get_loc(s) for s in sc.index[:top]] if (kind == "reversal" or regime.iloc[i]) else []
            if kind == "clenow":                             # keep holdings still in the top 20%... and still eligible; buy only in a good regime
                keep = set(c.columns.get_loc(s) for s in sc.index[:max(top, len(sc) // 5)])
                want = [j for j in hold if j in keep] + [j for j in want if j not in hold]
                want = want[:top]
            target = val / top
            for j in list(hold):
                if j not in want and C[i, j] == C[i, j]:
                    cash += hold.pop(j) * C[i, j] * (1 - COST / 200)
            for j in want:
                if C[i, j] != C[i, j]:
                    continue
                cur = hold.get(j, 0) * C[i, j]
                d = target - cur
                if abs(d) > 0.25 * target or j not in hold:
                    if d > 0:
                        d = min(d, cash)
                    hold[j] = hold.get(j, 0) + d / C[i, j]
                    cash -= d + abs(d) * COST / 200
        eq[i] = cash + sum(n * C[i, j] for j, n in hold.items() if C[i, j] == C[i, j])
    return pd.Series(eq, index=c.index)


def stats(eq: pd.Series, per_year: float) -> dict:
    eq = eq[eq > 0]
    if len(eq) < 10:
        return {}
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    r = eq.pct_change().dropna()
    dd = (eq / eq.cummax() - 1).min()
    return {"cagr": (eq.iloc[-1] / eq.iloc[0]) ** (1 / max(yrs, 0.1)) - 1, "dd": dd,
            "sharpe": r.mean() / r.std() * np.sqrt(per_year) if r.std() > 0 else 0, "yrs": yrs}


def report_strats(W, S, per_year, bench, label):
    print(f"\n=== {label}: {W['c'].shape[1]} stocks, {W['c'].index[0].date()} to {W['c'].index[-1].date()}, cost {COST}% a round trip")
    print(f"{'strategy':36s} {'trades':>7s} {'/yr':>6s} {'win%':>5s} {'avg net%':>8s} {'PF':>5s} | {'CAGR':>6s} {'maxDD':>6s} {'Sharpe':>6s} "
          f"{'1st half CAGR':>13s} {'2nd half CAGR':>13s}")
    b = stats(bench, per_year)
    out = []
    for name, st in S.items():
        tr, eq = simulate(W, st, per_year)
        if not len(tr):
            print(f"{name:36s} no trades")
            continue
        s = stats(eq, per_year)
        mid = eq.index[len(eq) // 2]
        s1, s2 = stats(eq[:mid], per_year), stats(eq[mid:], per_year)
        pf = tr[tr > 0].sum() / max(-tr[tr < 0].sum(), 1e-9)
        print(f"{name:36s} {len(tr):7d} {len(tr) / max(s['yrs'], 0.1):6.0f} {100 * (tr > 0).mean():5.1f} {tr.mean():+8.3f} {pf:5.2f} | "
              f"{s['cagr'] * 100:+5.1f}% {s['dd'] * 100:+5.0f}% {s['sharpe']:6.2f} {s1.get('cagr', 0) * 100:+12.1f}% {s2.get('cagr', 0) * 100:+12.1f}%   [{st['src']}]")
        out.append((s["cagr"], name, s))
    ew = (W["c"].pct_change(fill_method=None).mean(axis=1).fillna(0) + 1).cumprod()
    e = stats(ew, per_year)
    if e and per_year == 252:
        print(f"{'equal-weight hold of the same stocks':36s} {'':7s} {'':6s} {'':5s} {'':8s} {'':5s} | {e['cagr'] * 100:+5.1f}% {e['dd'] * 100:+5.0f}% {e['sharpe']:6.2f}"
              "   (same survivorship bias as the strategies: the fair yardstick)")
    if b:
        print(f"{'buy and hold the index':36s} {'':7s} {'':6s} {'':5s} {'':8s} {'':5s} | {b['cagr'] * 100:+5.1f}% {b['dd'] * 100:+5.0f}% {b['sharpe']:6.2f}")
    return out


def main() -> int:
    t0 = time.time()
    daily, hourly, idx, iname = load_in() if MARKET == "in" else load_us()
    print(f"market {MARKET}: {len(daily)} stocks daily, {len(hourly)} hourly, loaded in {time.time() - t0:.0f}s")
    if not daily:
        print("no daily data loaded: nothing to test")
        return 1
    Wd = {f: wide(daily, f) for f in "ohlcv"}
    Wd = {f: x.loc[x.index >= x.index[0]] for f, x in Wd.items()}
    ic = idx["c"].reindex(Wd["c"].index).ffill() if idx is not None else None
    bench = ic / ic.dropna().iloc[0] if ic is not None else None
    report_strats(Wd, daily_strategies(Wd), 252, bench.dropna() if bench is not None else pd.Series(dtype=float), f"{MARKET.upper()} daily swing")
    print(f"\n=== {MARKET.upper()} rotation portfolios (cost {COST}% a round trip)")
    for kind, name, src in (("clenow", "Clenow momentum, top 20, weekly", "Clenow, Stocks on the Move"),
                            ("mom12", "12-1 month momentum, top 20, monthly", "Jegadeesh & Titman (1993)"),
                            ("reversal", "weekly reversal: 10 worst losers above 200d", "short-term reversal (Lehmann 1990), Quantpedia")):
        eq = rebalance_portfolio(Wd, ic if ic is not None else Wd["c"].mean(axis=1), kind)
        eq = eq[eq.index >= eq.index[260]]
        s = stats(eq, 252)
        mid = eq.index[len(eq) // 2]
        s1, s2 = stats(eq[:mid], 252), stats(eq[mid:], 252)
        bb = stats(bench[bench.index >= eq.index[0]].dropna(), 252) if bench is not None else {}
        print(f"{name:46s} CAGR {s['cagr'] * 100:+5.1f}%  maxDD {s['dd'] * 100:+4.0f}%  Sharpe {s['sharpe']:.2f}  halves {s1['cagr'] * 100:+.1f}% / {s2['cagr'] * 100:+.1f}%"
              f"   index same dates {bb.get('cagr', 0) * 100:+.1f}% (DD {bb.get('dd', 0) * 100:.0f}%)   [{src}]")
    if hourly:
        Wh = {f: wide(hourly, f) for f in "ohlcv"}
        bh = Wh["c"].mean(axis=1)
        bh = (Wh["c"].pct_change().mean(axis=1).fillna(0) + 1).cumprod()
        report_strats(Wh, hourly_strategies(Wh), 252 * 7, bh, f"{MARKET.upper()} hourly (benchmark: equal-weight buy and hold of the same stocks)")
    print(f"\ndone in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
