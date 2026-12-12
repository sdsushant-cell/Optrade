"""12-1 month momentum, top 20, rebalanced monthly: a backtest and a forward paper portfolio.

Rule (Jegadeesh & Titman 1993, as tested in stratlab.py on the Nifty 200, 2015-26: about +27% a year, worst drop -19%):
  On the first session of each month rank every stock above its 200-day average by its return from 12 months ago
  to 1 month ago (the latest month is skipped: it tends to reverse). Hold the top 20 at equal weight. If the Nifty 50
  is below its own 200-day average, hold cash instead. A holding still in the top 20 is only topped up or trimmed when
  it is more than 25% off its equal share.
The paper book starts with Rs 10,00,000 and trades at the close of the first session of each month (or the first full
session the scanner sees in that month). Costs 0.30% round trip. No orders are placed.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

TOP = 20
COST_PCT = 0.30
CAPITAL = 1_000_000.0
BAND = 0.25
RULE = ("On the first session of each month, rank stocks above their 200-day average by the return from 12 months ago to 1 month ago "
        "and hold the top 20 at equal weight; hold cash while the Nifty 50 is below its 200-day average. "
        "Jegadeesh & Titman (1993) 12-1 momentum.")


def scores(close: pd.DataFrame) -> pd.DataFrame:
    return close.shift(21) / close.shift(252) - 1


def eligible(close: pd.DataFrame) -> pd.DataFrame:
    return close > close.rolling(200).mean()


def regime(idx: pd.Series | None, index: pd.Index) -> pd.Series:
    """True where the index closes above its 200-day average (True everywhere when there is no index data)."""
    if idx is None or idx.dropna().empty:
        return pd.Series(True, index=index)
    x = idx.reindex(index.union(idx.index)).ffill()
    return (x > x.rolling(200, min_periods=200).mean()).reindex(index).fillna(False)


def month_starts(index: pd.Index) -> np.ndarray:
    m = pd.Series(index.month, index=index)
    return (m != m.shift(1)).to_numpy() & (np.arange(len(index)) > 0)


def ranking(close: pd.DataFrame, i: int, n: int = TOP) -> list[tuple[str, float]]:
    sc = scores(close).iloc[i].where(eligible(close).iloc[i]).dropna().sort_values(ascending=False)
    return [(s, float(v)) for s, v in sc.iloc[:n].items()]


def _trade(hold: dict, cash: float, prices: dict, want: list[str], date: str, log: list | None):
    """Move hold (sym -> qty) toward equal weight in want at prices. Returns cash; appends trades to log."""
    val = cash + sum(q * prices[s] for s, q in hold.items() if s in prices)
    target = val / TOP
    for s in list(hold):
        if s not in want and s in prices:
            q = hold.pop(s)
            cash += q * prices[s] * (1 - COST_PCT / 200)
            if log is not None:
                log.append({"date": date, "sym": s, "side": "sell", "qty": q, "price": prices[s]})
    for s in want:
        p = prices.get(s)
        if not p or p != p:
            continue
        cur = hold.get(s, 0) * p
        d = target - cur
        if s in hold and abs(d) <= BAND * target:
            continue
        if d > 0:
            d = min(d, cash / (1 + COST_PCT / 200))
        if abs(d) < 1e-9:
            continue
        q = d / p
        hold[s] = hold.get(s, 0) + q
        cash -= d + abs(d) * COST_PCT / 200
        if log is not None:
            log.append({"date": date, "sym": s, "side": "buy" if d > 0 else "sell", "qty": abs(q), "price": p})
    return cash


def backtest(close: pd.DataFrame, idx: pd.Series | None) -> dict:
    """Replay the rule over the loaded history (starts once 252 sessions of history exist)."""
    if len(close) < 280:
        return {}
    C = close.ffill()
    sc, ok, reg, ms = scores(close), eligible(close), regime(idx, close.index), month_starts(close.index)
    cash, hold, eq, first = 1.0, {}, [], None
    for i in range(len(close)):
        prices = {s: v for s, v in C.iloc[i].items() if v == v}
        if ms[i] and i >= 252:
            first = first if first is not None else i
            r = sc.iloc[i].where(ok.iloc[i]).dropna().sort_values(ascending=False)
            want = list(r.index[:TOP]) if reg.iloc[i] else []
            cash = _trade(hold, cash, prices, want, "", None)
        if first is not None:
            eq.append((close.index[i], cash + sum(q * prices.get(s, 0) for s, q in hold.items())))
    if len(eq) < 20:
        return {}
    e = pd.Series([v for _, v in eq], index=[d for d, _ in eq])
    out = {"from": e.index[0].strftime("%Y-%m-%d"), **_stats(e), "curve": _thin(e)}
    if idx is not None and not idx.dropna().empty:
        b = idx.reindex(e.index).ffill().dropna()
        if len(b) > 20:
            out["bench"] = {**_stats(b / b.iloc[0]), "curve": _thin(b / b.iloc[0])}
    return out


def _stats(e: pd.Series) -> dict:
    yrs = max((e.index[-1] - e.index[0]).days / 365.25, 0.1)
    r = e.pct_change().dropna()
    return {"total_pct": (e.iloc[-1] / e.iloc[0] - 1) * 100, "cagr_pct": ((e.iloc[-1] / e.iloc[0]) ** (1 / yrs) - 1) * 100,
            "maxdd_pct": float((e / e.cummax() - 1).min() * 100), "sharpe": float(r.mean() / r.std() * math.sqrt(252)) if r.std() > 0 else 0.0,
            "years": round(yrs, 2)}


def _thin(e: pd.Series, n: int = 260) -> list:
    step = max(1, len(e) // n)
    pts = e.iloc[::step]
    if pts.index[-1] != e.index[-1]:
        pts = pd.concat([pts, e.iloc[-1:]])
    return [[d.strftime("%Y-%m-%d"), round(float(v / e.iloc[0]), 4)] for d, v in pts.items()]


class Book:
    """The forward paper portfolio, kept in a JSON file on the data volume."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.s = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            self.s = {}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def due(self, asof: str) -> bool:
        last = self.s.get("last_rebalance")
        return not last or last[:7] != asof[:7]

    def rebalance(self, asof: str, prices: dict, want: list[str], risk_on: bool, note: str):
        s = self.s
        if not s:
            s.update({"start": asof, "capital": CAPITAL, "cash": CAPITAL, "hold": {}, "cost_basis": {}, "trades": [], "rebalances": [], "values": []})
        hold = s["hold"]
        log: list = []
        s["cash"] = _trade(hold, s["cash"], prices, want if risk_on else [], asof, log)
        basis = s["cost_basis"]
        for t in log:
            if t["side"] == "buy":
                basis[t["sym"]] = basis.get(t["sym"], 0) + t["qty"] * t["price"] * (1 + COST_PCT / 200)
            else:
                q0 = t["qty"] + hold.get(t["sym"], 0)
                if t["sym"] in basis and q0 > 0:
                    basis[t["sym"]] *= hold.get(t["sym"], 0) / q0
                if t["sym"] not in hold:
                    basis.pop(t["sym"], None)
        for k in [k for k, q in hold.items() if q <= 1e-9]:
            hold.pop(k)
            basis.pop(k, None)
        s["trades"] = (s["trades"] + [{**t, "qty": round(t["qty"], 4)} for t in log])[-2000:]
        s["rebalances"].append({"date": asof, "risk_on": risk_on, "note": note, "bought": sorted({t["sym"] for t in log if t["side"] == "buy"}),
                                "sold": sorted({t["sym"] for t in log if t["side"] == "sell" and t["sym"] not in hold})})
        s["last_rebalance"] = asof
        self.mark(asof, prices)
        self.save()

    def splits(self, acts: dict):
        """A held stock's split or bonus multiplies the shares held (prices are adjusted to today's terms); the money paid
        for them is unchanged. acts: sym -> [(ex-date, ratio)]. Each event is applied once, and only to shares bought before it."""
        s = self.s
        done = set(s.setdefault("splits", []))
        changed = False
        for sym, lst in acts.items():
            q = s["hold"].get(sym)
            if not q:
                continue
            bought = max((t["date"] for t in s.get("trades", []) if t["sym"] == sym and t["side"] == "buy"), default=s.get("start", ""))
            for d, r in lst:
                k = f"{sym}|{d}"
                if k in done or d <= bought:
                    continue
                s["hold"][sym] = q = q * r
                done.add(k)
                changed = True
        if changed:
            s["splits"] = sorted(done)
            self.save()

    def mark(self, asof: str, prices: dict):
        s = self.s
        if not s:
            return
        v = s["cash"] + sum(q * prices.get(k, 0) for k, q in s["hold"].items())
        vals = [x for x in s["values"] if x[0] != asof]
        s["values"] = (vals + [[asof, round(v, 2)]])[-3000:]

    def view(self, prices: dict) -> dict:
        s = self.s
        if not s:
            return {}
        rows = []
        for k, q in s["hold"].items():
            p = prices.get(k)
            cost = s["cost_basis"].get(k, 0)
            val = q * p if p else None
            rows.append({"sym": k, "qty": q, "avg": cost / q if q else None, "last": p, "value": val,
                         "pnl": val - cost if val is not None else None, "ret_pct": (val / cost - 1) * 100 if val and cost else None})
        rows.sort(key=lambda r: -(r["value"] or 0))
        value = s["cash"] + sum(r["value"] or 0 for r in rows)
        return {"start": s["start"], "capital": s["capital"], "cash": s["cash"], "value": value, "ret_pct": (value / s["capital"] - 1) * 100,
                "holdings": rows, "rebalances": s["rebalances"][-24:][::-1], "trades": s["trades"][-200:][::-1], "values": s["values"][-500:],
                "last_rebalance": s.get("last_rebalance")}
