"""Swing strategies as data, backtested with vectorbt across every stock at once.

A strategy is a JSON spec, never code, so one read from plain English is checked and run safely:
  entry_all  conditions that must all hold on the signal day's close
  entry_any  optional: at least one of these must also hold
  exit_any   optional: any of these closes an open trade at that day's close
  stop / target  {"type": "atr"|"pct"|"none", "value": x}: x ATR(14) or x% from the entry
  trail_pct  optional trailing stop, % below the highest high since entry
  breakeven_atr  optional: once a close is this many ATR in profit, the stop moves to the entry price
  max_days   optional: exit at the close after this many sessions
A condition compares two expressions: {"left": expr, "op": ">", "right": expr}; ops > < >= <= crosses_above crosses_below.
An expression: {"ind": name, "n": period, "of": field, "k": width, "shift": sessions back, "mult": factor, "value": constant}.

Trades enter at the signal day's close. Stops and targets are checked from the next session on daily high/low;
a gap through a level fills at the open, and if one day touches both, the stop is assumed.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import re

import numpy as np
import pandas as pd

log = logging.getLogger("strategy")
COST_PCT = 0.25                      # round trip: STT on delivery both ways, exchange fees, stamp duty, GST

INDICATORS = {
    "close": "close", "open": "open", "high": "high", "low": "low", "volume": "volume", "value": "a constant number",
    "sma": "simple moving average of n sessions (of: close by default)", "ema": "exponential moving average of n sessions",
    "rsi": "RSI over n sessions (14 by default)", "atr": "average true range over n sessions (14 by default)",
    "highest": "highest value of the field over the last n sessions (of: high by default)",
    "lowest": "lowest value of the field over the last n sessions (of: low by default)",
    "avg_volume": "average volume over n sessions", "roc": "% change over n sessions",
    "bb_upper": "upper Bollinger band (n sessions, k standard deviations)", "bb_lower": "lower Bollinger band", "bb_mid": "Bollinger middle band",
    "macd": "MACD line (12, 26)", "macd_signal": "MACD signal line (9)", "macd_hist": "MACD histogram",
    "stoch_k": "stochastic %K over n sessions", "adx": "ADX trend strength over n sessions (14 by default)",
    "day_change": "% change from the previous close", "gap": "% gap of the open over the previous close",
    "turnover": "average traded value (close x volume) over n candles: a stand-in for company size, as market cap is not in the data",
}
FIELDS = ["close", "open", "high", "low", "volume", "rsi"]
OPS = [">", "<", ">=", "<=", "crosses_above", "crosses_below"]
NAMES = {"close": "close", "open": "open", "high": "high", "low": "low", "volume": "volume", "sma": "SMA", "ema": "EMA", "rsi": "RSI",
         "atr": "ATR", "highest": "highest", "lowest": "lowest", "avg_volume": "average volume", "roc": "change", "bb_upper": "upper Bollinger band",
         "bb_lower": "lower Bollinger band", "bb_mid": "Bollinger mid band", "macd": "MACD", "macd_signal": "MACD signal", "macd_hist": "MACD histogram",
         "stoch_k": "stochastic %K", "adx": "ADX", "day_change": "day's change %", "gap": "opening gap %",
         "turnover": "average traded value"}

# ---------- JSON schema (for validation) ----------
_num = {"type": ["number", "null"]}
_int = {"type": ["integer", "null"]}
EXPR = {"type": "object", "additionalProperties": False, "required": ["ind", "n", "of", "k", "shift", "mult", "value"],
        "properties": {"ind": {"type": "string", "enum": list(INDICATORS)}, "n": _int,
                       "of": {"type": ["string", "null"], "enum": FIELDS + [None]}, "k": _num, "shift": _int, "mult": _num, "value": _num}}
COND = {"type": "object", "additionalProperties": False, "required": ["left", "op", "right"],
        "properties": {"left": EXPR, "op": {"type": "string", "enum": OPS}, "right": EXPR}}
LEVEL = {"type": "object", "additionalProperties": False, "required": ["type", "value"],
         "properties": {"type": {"type": "string", "enum": ["atr", "pct", "none"]}, "value": _num}}
SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["name", "summary", "entry_all", "entry_any", "exit_any", "stop", "target", "trail_pct", "breakeven_atr", "max_days", "unsupported"],
          "properties": {"name": {"type": "string"}, "summary": {"type": "string"},
                         "entry_all": {"type": "array", "items": COND}, "entry_any": {"type": "array", "items": COND},
                         "exit_any": {"type": "array", "items": COND}, "stop": LEVEL, "target": LEVEL,
                         "trail_pct": _num, "breakeven_atr": _num, "max_days": _int, "unsupported": {"type": "string"}}}


def E(ind, n=None, of=None, k=None, shift=0, mult=None, value=None) -> dict:
    return {"ind": ind, "n": n, "of": of, "k": k, "shift": shift, "mult": mult, "value": value}


def C(left, op, right) -> dict:
    return {"left": left, "op": op, "right": right}


def V(x) -> dict:
    return E("value", value=x)


BUILTINS = [
    {"name": "Breakout", "builtin": True,
     "summary": "Close above the highest high of the previous 55 sessions on at least 1.5x the 20-day average volume, in an uptrend "
                "(close above the 200-day average, 50-day above 200-day), RSI below 80.",
     "entry_all": [C(E("close"), ">", E("highest", 55, "high", shift=1)), C(E("volume"), ">=", E("avg_volume", 20, shift=1, mult=1.5)),
                   C(E("close"), ">", E("sma", 200)), C(E("sma", 50), ">", E("sma", 200)), C(E("rsi", 14), "<", V(80))],
     "entry_any": [], "exit_any": [], "stop": {"type": "atr", "value": 2}, "target": {"type": "atr", "value": 4},
     "trail_pct": None, "breakeven_atr": 2, "max_days": 20, "unsupported": ""},
    {"name": "Pullback", "builtin": True,
     "summary": "In an uptrend (close above the 200-day average, 50-day above 200-day, 20-day EMA above the 50-day), price dipped to within 1% "
                "of the 20-day EMA or RSI fell below 45 in the 3 sessions before; today it closes above yesterday's high and the 20-day EMA, RSI 45-70.",
     "entry_all": [C(E("close"), ">", E("sma", 200)), C(E("sma", 50), ">", E("sma", 200)), C(E("ema", 20), ">", E("sma", 50)),
                   C(E("close"), ">", E("ema", 20)), C(E("close"), ">", E("high", shift=1)), C(E("rsi", 14), ">=", V(45)), C(E("rsi", 14), "<=", V(70))],
     "entry_any": [C(E("lowest", 3, "low", shift=1), "<=", E("ema", 20, shift=1, mult=1.01)), C(E("lowest", 3, "rsi", shift=1), "<", V(45))],
     "exit_any": [], "stop": {"type": "atr", "value": 2}, "target": {"type": "atr", "value": 4},
     "trail_pct": None, "breakeven_atr": 2, "max_days": 20, "unsupported": ""},
    {"name": "52-week high", "builtin": True,
     "summary": "Close crosses above the highest high of the past 252 sessions (a new 52-week high) while above the 200-day average. "
                "Ride the trend: exit on a close below the 50-day average, stop 10% below entry, at most 250 sessions "
                "(George & Hwang 2004; in the 2015-26 Nifty 200 test it made about 18% a year, 10 positions at a time).",
     "entry_all": [C(E("close"), "crosses_above", E("highest", 252, "high", shift=1)), C(E("close"), ">", E("sma", 200))],
     "entry_any": [], "exit_any": [C(E("close"), "<", E("sma", 50))], "stop": {"type": "pct", "value": 10}, "target": {"type": "none", "value": None},
     "trail_pct": None, "breakeven_atr": None, "max_days": 250, "unsupported": ""},
    {"name": "Minervini", "builtin": True,
     "summary": "Minervini's trend template (close > 50-day > 150-day > 200-day average, the 200-day rising for a month, at least 30% above the "
                "52-week low and within 25% of the 52-week high) plus a close above the past 20 sessions' high on 1.5x the 50-day average volume. "
                "Exit on a close below the 50-day average, stop 8% below entry, at most 250 sessions (about 18% a year in the 2015-26 test).",
     "entry_all": [C(E("close"), ">", E("sma", 50)), C(E("sma", 50), ">", E("sma", 150)), C(E("sma", 150), ">", E("sma", 200)),
                   C(E("sma", 200), ">", E("sma", 200, shift=20)), C(E("close"), ">=", E("lowest", 252, "low", mult=1.3)),
                   C(E("close"), ">=", E("highest", 252, "high", mult=0.75)), C(E("close"), ">", E("highest", 20, "high", shift=1)),
                   C(E("volume"), ">", E("avg_volume", 50, shift=1, mult=1.5))],
     "entry_any": [], "exit_any": [C(E("close"), "<", E("sma", 50))], "stop": {"type": "pct", "value": 8}, "target": {"type": "none", "value": None},
     "trail_pct": None, "breakeven_atr": None, "max_days": 250, "unsupported": ""},
]


# ---------- validation ----------
class SpecError(ValueError):
    pass


def validate(spec: dict) -> dict:
    """Check a spec against the language and clamp numbers to sane ranges. Returns a cleaned copy."""
    if not isinstance(spec, dict):
        raise SpecError("The strategy must be a JSON object")
    s = copy.deepcopy(spec)
    s["name"] = re.sub(r"[^\w &+\-/().%]", "", str(s.get("name") or "Custom"))[:60].strip() or "Custom"
    s["summary"] = str(s.get("summary") or "")[:600]
    s["unsupported"] = str(s.get("unsupported") or "")[:900]

    def expr(e, where):
        if not isinstance(e, dict) or e.get("ind") not in INDICATORS:
            raise SpecError(f"{where}: unknown indicator {e.get('ind') if isinstance(e, dict) else e!r}")
        out = {k: e.get(k) for k in ("ind", "n", "of", "k", "shift", "mult", "value")}
        if out["ind"] == "value":
            if not isinstance(out["value"], (int, float)):
                raise SpecError(f"{where}: a constant needs a number")
        if out["n"] is not None:
            out["n"] = int(out["n"])
            if not 1 <= out["n"] <= 400:
                raise SpecError(f"{where}: period {out['n']} is outside 1-400")
        if out["of"] is not None and out["of"] not in FIELDS:
            raise SpecError(f"{where}: cannot take {out['ind']} of {out['of']}")
        out["shift"] = int(out["shift"] or 0)
        if not 0 <= out["shift"] <= 250:
            raise SpecError(f"{where}: shift must be 0-250 sessions")
        if out["k"] is not None and not 0 < float(out["k"]) <= 5:
            raise SpecError(f"{where}: band width k must be 0-5")
        return out

    def conds(key, need):
        a = s.get(key) or []
        if not isinstance(a, list) or len(a) > 12:
            raise SpecError(f"{key} must be a list of at most 12 conditions")
        out = []
        for i, c in enumerate(a):
            w = f"{key}[{i + 1}]"
            if not isinstance(c, dict) or c.get("op") not in OPS:
                raise SpecError(f"{w}: comparison must be one of {', '.join(OPS)}")
            out.append({"left": expr(c.get("left"), w), "op": c["op"], "right": expr(c.get("right"), w)})
        if need and not out:
            raise SpecError("The strategy needs at least one entry condition")
        return out

    s["entry_all"], s["entry_any"], s["exit_any"] = conds("entry_all", not s.get("rotate")), conds("entry_any", False), conds("exit_any", False)
    for k, lo, hi in (("stop", 0.1, 50), ("target", 0.1, 200)):
        lv = s.get(k) or {"type": "none", "value": None}
        if lv.get("type") not in ("atr", "pct", "none"):
            raise SpecError(f"{k} type must be atr, pct or none")
        if lv["type"] != "none":
            v = float(lv.get("value") or 0)
            if not lo <= v <= hi:
                raise SpecError(f"{k} {v} is outside {lo}-{hi}")
            lv = {"type": lv["type"], "value": v}
        else:
            lv = {"type": "none", "value": None}
        s[k] = lv
    for k, lo, hi in (("trail_pct", 0.5, 50), ("breakeven_atr", 0.1, 20)):
        if s.get(k) is not None:
            s[k] = float(s[k])
            if not lo <= s[k] <= hi:
                raise SpecError(f"{k} {s[k]} is outside {lo}-{hi}")
    if s.get("max_days") is not None:
        s["max_days"] = int(s["max_days"])
        if not 1 <= s["max_days"] <= 250:
            raise SpecError("max_days must be 1-250")
    if s.get("bars") not in (None, "day", "week", "month"):
        raise SpecError("bars must be day, week or month")
    s["bars"] = s.get("bars") or None
    rot = s.get("rotate")
    if rot:
        if not isinstance(rot, dict):
            raise SpecError("rotate must be an object: every, top, rank, order")
        every, top = int(rot.get("every") or 1), int(rot.get("top") or 0)
        if not 1 <= every <= 60:
            raise SpecError("rotate.every must be 1-60 candles")
        if not 1 <= top <= 100:
            raise SpecError("rotate.top must be 1-100 stocks")
        if rot.get("order", "desc") not in ("desc", "asc"):
            raise SpecError("rotate.order must be desc or asc")
        s["rotate"] = {"every": every, "top": top, "rank": expr(rot.get("rank") or {"ind": "turnover", "n": 63}, "rotate.rank"),
                       "order": rot.get("order", "desc")}
        return s                                   # held until the next rebalance: no stop/target/time exit needed
    s["rotate"] = None
    if s["stop"]["type"] == "none" and s["target"]["type"] == "none" and not s["exit_any"] and not s.get("max_days") and not s.get("trail_pct"):
        s["max_days"] = 20             # something must close the trade
        s["unsupported"] = (s["unsupported"] + " No exit was given, so trades close after 20 sessions.").strip()
    return s


# ---------- describing ----------
def describe_expr(e: dict) -> str:
    i = e["ind"]
    if i == "value":
        return f"{e['value']:g}"
    n = e.get("n")
    of = e.get("of")
    if i in ("sma", "ema"):
        t = f"{n or 20}-day {NAMES[i]}" + (f" of {of}" if of and of != "close" else "")
    elif i in ("highest", "lowest"):
        t = f"{i} {of or ('high' if i == 'highest' else 'low')} of {n or 20} sessions"
    elif i in ("rsi", "atr", "adx", "stoch_k", "roc", "avg_volume", "turnover"):
        t = f"{n or (14 if i in ('rsi', 'atr', 'adx', 'stoch_k') else 20)}-day {NAMES[i]}"
    elif i.startswith("bb_"):
        t = f"{NAMES[i]} ({n or 20}, {e.get('k') or 2:g})"
    else:
        t = NAMES.get(i, i)
    if e.get("shift"):
        t += " yesterday" if e["shift"] == 1 else f" {e['shift']} sessions ago"
    if e.get("mult") not in (None, 1):
        t = f"{e['mult']:g} × {t}"
    return t


def describe_cond(c: dict) -> str:
    op = {"crosses_above": "crosses above", "crosses_below": "crosses below"}.get(c["op"], c["op"])
    return f"{describe_expr(c['left'])} {op} {describe_expr(c['right'])}"


UNIT = {"week": ("week", "weeks"), "month": ("month", "months")}


def describe(s: dict) -> str:
    txt = _describe(s)
    if s.get("bars") in UNIT:
        one, many = UNIT[s["bars"]]
        txt = txt.replace("-day ", f"-{one} ").replace(" sessions", f" {many}").replace("yesterday", f"last {one}")
    return txt


def _describe(s: dict) -> str:
    rot = s.get("rotate")
    if rot:
        unit = {"week": "week", "month": "month"}.get(s.get("bars"), "candle")
        every = f"every {unit}" if rot["every"] == 1 else f"every {rot['every']} {unit}s"
        filt = "; ".join(describe_cond(c) for c in s["entry_all"]) or "any stock"
        if s["entry_any"]:
            filt += " and at least one of: " + "; or ".join(describe_cond(c) for c in s["entry_any"])
        return (f"Rotation, {every}: from {'the stocks where ' + filt if s['entry_all'] else 'all stocks'}, buy the {rot['top']} with the "
                f"{'highest' if rot['order'] == 'desc' else 'lowest'} {describe_expr(rot['rank'])}, equal money in each, at the close. "
                f"Hold until the next rebalance; then sell those no longer in the list and buy the newcomers (a stock still in the list is kept).")
    parts = ["Buy at the close when " + "; ".join(describe_cond(c) for c in s["entry_all"])]
    if s["entry_any"]:
        parts.append("and at least one of: " + "; or ".join(describe_cond(c) for c in s["entry_any"]))
    ex = []
    for k, w in (("stop", "stop"), ("target", "target")):
        lv = s[k]
        if lv["type"] == "atr":
            ex.append(f"{w} {lv['value']:g} ATR {'below' if k == 'stop' else 'above'} entry")
        elif lv["type"] == "pct":
            ex.append(f"{w} {lv['value']:g}% {'below' if k == 'stop' else 'above'} entry")
    if s.get("trail_pct"):
        ex.append(f"trailing stop {s['trail_pct']:g}% under the highest high")
    if s.get("breakeven_atr"):
        ex.append(f"stop to entry once {s['breakeven_atr']:g} ATR in profit")
    if s["exit_any"]:
        ex.append("sell at the close when " + "; or ".join(describe_cond(c) for c in s["exit_any"]))
    if s.get("max_days"):
        ex.append(f"sell at the close after {s['max_days']} sessions")
    return ". ".join(parts) + ". Exit: " + (", ".join(ex) or "none") + "."


# ---------- evaluating on wide frames (dates x stocks) ----------
class Panel:
    """OHLCV of every stock as date x symbol frames, with an indicator cache."""

    def __init__(self, bars: dict[str, list[list]]):
        frames = {}
        for j, f in enumerate(("open", "high", "low", "close", "volume")):
            frames[f] = pd.DataFrame({s: pd.Series([r[j + 1] for r in b], index=pd.to_datetime([r[0] for r in b])) for s, b in bars.items()}).sort_index()
        self.f = frames
        self.cache: dict[str, pd.DataFrame] = {}
        self.index, self.columns = frames["close"].index, frames["close"].columns

    def field(self, name: str) -> pd.DataFrame:
        return self.ind(E("rsi", 14)) if name == "rsi" else self.f[name]

    def ind(self, e: dict) -> pd.DataFrame:
        key = json.dumps({k: e.get(k) for k in ("ind", "n", "of", "k", "value")}, sort_keys=True)
        if key not in self.cache:
            self.cache[key] = self._compute(e)
        x = self.cache[key]
        if e.get("shift"):
            x = x.shift(e["shift"])
        if e.get("mult") not in (None, 1):
            x = x * e["mult"]
        return x

    def _compute(self, e: dict) -> pd.DataFrame | float:
        i, n, of, k = e["ind"], e.get("n"), e.get("of"), e.get("k")
        c, h, l = self.f["close"], self.f["high"], self.f["low"]
        if i in self.f:
            return self.f[i]
        if i == "value":
            return pd.DataFrame(float(e["value"]), index=self.index, columns=self.columns)
        if i == "sma":
            return self.field(of or "close").rolling(n or 20).mean()
        if i == "ema":
            return self.field(of or "close").ewm(span=n or 20, adjust=False).mean()
        if i == "avg_volume":
            return self.f["volume"].rolling(n or 20).mean()
        if i == "turnover":
            return (c * self.f["volume"]).rolling(n or 20, min_periods=max(1, (n or 20) // 2)).mean()
        if i == "highest":
            return self.field(of or "high").rolling(n or 20).max()
        if i == "lowest":
            return self.field(of or "low").rolling(n or 20).min()
        if i == "roc":
            return (c / c.shift(n or 10) - 1) * 100
        if i == "day_change":
            return (c / c.shift(1) - 1) * 100
        if i == "gap":
            return (self.f["open"] / c.shift(1) - 1) * 100
        if i == "rsi":
            d = c.diff()
            a = 1 / (n or 14)
            up = d.clip(lower=0).ewm(alpha=a, adjust=False).mean()
            dn = (-d.clip(upper=0)).ewm(alpha=a, adjust=False).mean()
            return 100 - 100 / (1 + up / dn.replace(0, np.nan))
        if i == "atr":
            return self._tr().ewm(alpha=1 / (n or 14), adjust=False).mean()
        if i.startswith("bb_"):
            m = c.rolling(n or 20).mean()
            sd = c.rolling(n or 20).std()
            return m if i == "bb_mid" else m + (k or 2) * sd if i == "bb_upper" else m - (k or 2) * sd
        if i.startswith("macd"):
            macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
            sig = macd.ewm(span=9, adjust=False).mean()
            return macd if i == "macd" else sig if i == "macd_signal" else macd - sig
        if i == "stoch_k":
            lo, hi = l.rolling(n or 14).min(), h.rolling(n or 14).max()
            return (c - lo) / (hi - lo).replace(0, np.nan) * 100
        if i == "adx":
            p = n or 14
            up, dn = h.diff(), -l.diff()
            pdm = up.where((up > dn) & (up > 0), 0.0)
            mdm = dn.where((dn > up) & (dn > 0), 0.0)
            atr = self._tr().ewm(alpha=1 / p, adjust=False).mean()
            pdi = 100 * pdm.ewm(alpha=1 / p, adjust=False).mean() / atr
            mdi = 100 * mdm.ewm(alpha=1 / p, adjust=False).mean() / atr
            dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
            return dx.ewm(alpha=1 / p, adjust=False).mean()
        raise SpecError(f"unknown indicator {i}")

    def _tr(self):
        c, h, l = self.f["close"], self.f["high"], self.f["low"]
        pc = c.shift(1)
        return pd.concat([(h - l), (h - pc).abs(), (l - pc).abs()]).groupby(level=0).max().reindex(self.index)

    def cond(self, c: dict) -> pd.DataFrame:
        key = "cond" + json.dumps(c, sort_keys=True)
        if key not in self.cache:
            self.cache[key] = self._cond(c)
        return self.cache[key]

    def _cond(self, c: dict) -> pd.DataFrame:
        a, b = self.ind(c["left"]), self.ind(c["right"])
        op = c["op"]
        if op == ">":
            r = a > b
        elif op == "<":
            r = a < b
        elif op == ">=":
            r = a >= b
        elif op == "<=":
            r = a <= b
        elif op == "crosses_above":
            r = (a > b) & (a.shift(1) <= b.shift(1))
        else:
            r = (a < b) & (a.shift(1) >= b.shift(1))
        return r.fillna(False).astype(bool)


def signals(p: Panel, s: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    ent = pd.DataFrame(True, index=p.index, columns=p.columns)
    for c in s["entry_all"]:
        ent &= p.cond(c)
    if s["entry_any"]:
        anyc = pd.DataFrame(False, index=p.index, columns=p.columns)
        for c in s["entry_any"]:
            anyc |= p.cond(c)
        ent &= anyc
    ext = pd.DataFrame(False, index=p.index, columns=p.columns)
    for c in s["exit_any"]:
        ext |= p.cond(c)
    ent &= p.f["close"].notna()
    return ent, ext


def reasoner(p: Panel, s: dict):
    """f(row, col) -> the entry conditions with the actual numbers on that day."""
    parts = []
    for c in s["entry_all"] + s["entry_any"]:
        parts.append((c, p.ind(c["left"]).values, p.ind(c["right"]).values, p.cond(c).values, c in s["entry_any"]))

    def fmt(v):
        return f"{v:,.0f}" if abs(v) >= 1e5 else f"{v:,.2f}"

    def f(i: int, j: int) -> str:
        out = []
        for c, a, b, ok, optional in parts:
            if optional and not ok[i, j]:
                continue
            if np.isnan(a[i, j]) or np.isnan(b[i, j]):
                continue
            rb = describe_expr(c["right"]) if c["right"]["ind"] == "value" else f"{describe_expr(c['right'])} {fmt(b[i, j])}"
            out.append(f"{describe_expr(c['left'])} {fmt(a[i, j])} {c['op'].replace('_', ' ')} {rb}")
        return "; ".join(out) + "."
    return f


# ---------- vectorbt ----------
_NB = {}


def _nb():
    """Compile the two numba hooks once (cached on disk across restarts when NUMBA_CACHE_DIR is set)."""
    if _NB:
        return _NB
    from numba import njit

    @njit(cache=True)
    def signal_fn(c, entries, exits, entry_i, max_days):
        # entries/exits come from the strategy; the time exit needs the bar the position was opened on
        if c.position_now == 0:
            if entries[c.i, c.col]:
                entry_i[c.col] = c.i
                return True, False, False, False
            return False, False, False, False
        if exits[c.i, c.col] or (max_days > 0 and c.i - entry_i[c.col] >= max_days):
            return False, True, False, False
        return False, False, False, False

    @njit(cache=True)
    def adjust_sl(c, close, atr, be_atr):
        # move the stop to the entry once yesterday's close is be_atr ATR above it (no look-ahead into today's close)
        if be_atr > 0 and c.position_now > 0 and not np.isnan(c.curr_stop) and c.curr_stop > 0 and not c.curr_trail and c.i > c.init_i:
            a = atr[c.init_i, c.col]
            if close[c.i - 1, c.col] >= c.init_price + be_atr * a:
                return 0.0, False
        return c.curr_stop, c.curr_trail

    _NB.update(signal=signal_fn, adjust=adjust_sl)
    return _NB


def run(p: Panel, s: dict, start=None) -> dict:
    """Backtest a validated spec on every stock. Returns trades, open positions and today's signals."""
    import vectorbt as vbt

    ent, ext = signals(p, s)
    if start is not None:
        ent &= pd.Series(p.index >= start, index=p.index).values[:, None]
    close = p.f["close"]
    atr = p.ind(E("atr", 14))

    def level(lv):
        if lv["type"] == "atr":
            return (lv["value"] * atr / close).values
        if lv["type"] == "pct":
            return lv["value"] / 100
        return np.nan
    sl = level(s["stop"])
    trail = bool(s.get("trail_pct"))
    if trail:
        sl = s["trail_pct"] / 100
    nb = _nb()
    pf = vbt.Portfolio.from_signals(
        close, open=p.f["open"], high=p.f["high"], low=p.f["low"],
        signal_func_nb=nb["signal"],
        signal_args=(ent.values, ext.values, np.full(close.shape[1], -1, dtype=np.int64), int(s.get("max_days") or 0)),
        sl_stop=sl, sl_trail=trail, tp_stop=level(s["target"]),
        adjust_sl_func_nb=nb["adjust"], adjust_sl_args=(close.values, atr.values, float(s.get("breakeven_atr") or 0)),
        fees=COST_PCT / 200, init_cash=100.0, size=np.inf, freq="1D")
    rec = pf.trades.values                        # structured array; status 0 = open, 1 = closed
    tp = level(s["target"])
    cols = list(close.columns)
    intraday = bool(((close.index.hour != 0) | (close.index.minute != 0)).any())
    dates = close.index.strftime("%Y-%m-%d %H:%M" if intraday else "%Y-%m-%d")
    high, low, cv, av, opn = p.f["high"].values, p.f["low"].values, close.values, atr.values, p.f["open"].values
    rsi = p.ind(E("rsi", 14)).values
    trades, active = [], []
    for r in rec:
        j, ei, xi = int(r["col"]), int(r["entry_idx"]), int(r["exit_idx"])
        e = float(r["entry_price"])
        sym = cols[j]
        stop0 = e * (1 - (sl if np.isscalar(sl) else sl[ei, j])) if not (np.isscalar(sl) and np.isnan(sl)) else None
        t = {"_i": ei, "_j": j, "sym": sym, "setup": s["name"], "signal_date": dates[ei], "entry_date": dates[ei], "entry": e, "stop0": stop0,
             "tgt": e * (1 + tp[ei, j]) if s["target"]["type"] == "atr" else (e * (1 + tp) if s["target"]["type"] == "pct" else None),
             "atr": float(av[ei, j]), "rsi": float(rsi[ei, j])}
        seg_h, seg_l = high[ei + 1:xi + 1, j], low[ei + 1:xi + 1, j]
        if int(r["status"]) == 1:                     # closed
            x = float(r["exit_price"])
            ret = float(r["return"]) * 100
            t.update({"exit_date": dates[xi], "exit": x, "days": xi - ei, "ret_pct": ret,
                      "r": (x - e) / (e - stop0) if stop0 and e > stop0 else None,
                      "mfe_pct": (np.nanmax(seg_h) / e - 1) * 100 if len(seg_h) else 0.0,
                      "mae_pct": (np.nanmin(seg_l) / e - 1) * 100 if len(seg_l) else 0.0})
            t["exit_code"], t["exit_why"] = _exit_reason(t, s, opn[xi, j], ext.values[xi, j])
            trades.append(t)
        else:
            last = float(cv[-1, j])
            be = bool(s.get("breakeven_atr")) and stop0 is not None and any(cv[ei:len(cv) - 1, j] >= e + s["breakeven_atr"] * av[ei, j])
            t.update({"last": last, "days": len(cv) - 1 - ei, "ret_pct": (last / e - 1) * 100,
                      "r": (last - e) / (e - stop0) if stop0 and e > stop0 else None, "be": be,
                      "stop": e if be else (e * (1 - s["trail_pct"] / 100) if trail else stop0)})
            active.append(t)
    why = reasoner(p, s)
    today = []
    last_i = len(close) - 1
    for j in np.flatnonzero(ent.values[last_i]):
        sym = cols[j]
        c, a = float(cv[last_i, j]), float(av[last_i, j])
        st = c - s["stop"]["value"] * a if s["stop"]["type"] == "atr" else c * (1 - s["stop"]["value"] / 100) if s["stop"]["type"] == "pct" else None
        if trail:
            st = c * (1 - s["trail_pct"] / 100)
        tg = c + s["target"]["value"] * a if s["target"]["type"] == "atr" else c * (1 + s["target"]["value"] / 100) if s["target"]["type"] == "pct" else None
        pc = cv[last_i - 1, j] if last_i else c
        vavg = p.f["volume"].iloc[last_i - 20:last_i, j].mean() if last_i >= 20 else None
        today.append({"sym": sym, "setup": s["name"], "date": dates[last_i], "close": c, "atr": a, "rsi": float(rsi[last_i, j]),
                      "stop": st, "tgt": tg, "risk_pct": (c - st) / c * 100 if st else None,
                      "volx": float(p.f["volume"].values[last_i, j] / vavg) if vavg else None, "chg_pct": (c / pc - 1) * 100,
                      "why": why(last_i, j)})
    for t in trades + active:
        t["why"] = why(t.pop("_i"), t.pop("_j"))
    for t in trades + active + today:
        for k, v in t.items():
            if isinstance(v, np.generic):
                t[k] = v.item()
            if isinstance(t[k], float) and not np.isfinite(t[k]):
                t[k] = None
    return {"trades": trades, "active": active, "signals": today}


def _exit_reason(t, s, open_px, signal_exit) -> tuple[str, str]:
    x, e = t["exit"], t["entry"]
    tol = e * 1e-6
    if t.get("tgt") and x >= t["tgt"] - tol:
        return ("target_gap", f"opened at {x:,.2f}, above the {t['tgt']:,.2f} target") if abs(x - open_px) < tol and x > t["tgt"] + tol else ("target", f"reached the {t['tgt']:,.2f} target")
    if s.get("breakeven_atr") and x <= e + tol and (not t.get("stop0") or x > t["stop0"] + tol):
        if x < e - tol:
            return "breakeven_gap", f"opened at {x:,.2f}, below the {e:,.2f} breakeven stop"
        return "breakeven", f"fell back to the {e:,.2f} entry after the stop was moved there"
    if t.get("stop0") and x <= t["stop0"] + tol and not s.get("trail_pct"):
        return ("stop_gap", f"opened at {x:,.2f}, below the {t['stop0']:,.2f} stop") if abs(x - open_px) < tol and x < t["stop0"] - tol else ("stop", f"hit the {t['stop0']:,.2f} stop")
    if signal_exit:
        return "signal", f"exit condition met, sold at the close {x:,.2f}"
    if s.get("max_days") and t["days"] >= s["max_days"]:
        return "time", f"{s['max_days']} sessions passed, sold at the close {x:,.2f}"
    if s.get("trail_pct"):
        return "trail", f"trailing stop hit at {x:,.2f}"
    return "other", f"sold at {x:,.2f}"


def stats(trades: list[dict]) -> dict:
    n = len(trades)
    if not n:
        return {"n": 0}
    wins = [t for t in trades if t["ret_pct"] > 0]
    gw = sum(t["ret_pct"] for t in wins)
    gl = -sum(t["ret_pct"] for t in trades if t["ret_pct"] <= 0)
    rs = [t["r"] for t in trades if t.get("r") is not None]
    losses = [t["ret_pct"] for t in trades if t["ret_pct"] <= 0]
    aw = gw / len(wins) if wins else None
    al = sum(losses) / len(losses) if losses else None
    streak = run = 0
    for t in sorted(trades, key=lambda t: str(t.get("exit_date") or "")):     # longest run of losing trades, in exit order
        run = run + 1 if t["ret_pct"] <= 0 else 0
        streak = max(streak, run)
    return {"n": n, "win_pct": len(wins) / n * 100, "avg_ret": sum(t["ret_pct"] for t in trades) / n, "avg_r": sum(rs) / len(rs) if rs else None,
            "pf": gw / gl if gl else None, "avg_days": sum(t["days"] for t in trades) / n,
            "best": max(t["ret_pct"] for t in trades), "worst": min(t["ret_pct"] for t in trades),
            "avg_win": aw, "avg_loss": al, "payoff": aw / -al if aw and al else None, "max_losing_streak": streak}


# ---------- weekly / monthly candles, and rank-and-hold rotation ----------
def resample(rows: list[list], unit: str) -> list[list]:
    """Daily candles [date, o, h, l, c, v] -> weekly (Monday-Friday) or monthly ones, each dated by its last session."""
    out, key, cur = [], None, None
    for r in rows:
        d = dt.date.fromisoformat(r[0][:10])
        k = d.isocalendar()[:2] if unit == "week" else (d.year, d.month)
        if k != key:
            if cur:
                out.append(cur)
            key, cur = k, [r[0][:10], r[1], r[2], r[3], r[4], r[5]]
        else:
            cur[0], cur[2], cur[3], cur[4], cur[5] = r[0][:10], max(cur[2], r[2]), min(cur[3], r[3]), r[4], cur[5] + r[5]
    if cur:
        out.append(cur)
    return out


def rotate_run(p: Panel, s: dict, start=None, bench: pd.Series | None = None) -> dict:
    """Rank-and-hold: on every rebalance candle, hold the top N stocks (by the rank expression) among those passing the entry
    conditions, equal money in each; sell the ones that drop out, keep the ones that stay. Costs COST_PCT round trip."""
    rot = s["rotate"]
    close = p.f["close"]
    px = close.ffill().values
    elig, _ = signals(p, s)
    rank = p.ind(rot["rank"]).values
    ok = elig.values & np.isfinite(rank) & np.isfinite(close.values)
    cols, idx = list(close.columns), close.index
    intraday = bool(((idx.hour != 0) | (idx.minute != 0)).any())
    dates = idx.strftime("%Y-%m-%d %H:%M" if intraday else "%Y-%m-%d")
    i0 = int(np.searchsorted(idx.values, np.datetime64(start))) if start is not None else 0
    fee = COST_PCT / 200
    why0 = reasoner(p, s)
    unit = {"week": "-week ", "month": "-month "}.get(s.get("bars"))
    why = (lambda i, j: why0(i, j).replace("-day ", unit)) if unit else why0
    cash, hold, eq, trades, book, inv = 1.0, {}, [], [], [], []       # hold: j -> [qty, entry_i, entry_px, cost]

    def picks(i):
        js = np.flatnonzero(ok[i])
        if not len(js):
            return []
        v = rank[i, js]
        order = np.argsort(-v if rot["order"] == "desc" else v, kind="stable")
        return [int(js[k]) for k in order[:rot["top"]]]

    for i in range(i0, len(idx)):
        if (i - i0) % rot["every"] == 0:
            want = picks(i)
            value = cash + sum(q * px[i, j] for j, (q, *_ ) in hold.items())
            for j in [j for j in hold if j not in want]:
                q, ei, ep, cost = hold.pop(j)
                x = px[i, j]
                cash += q * x * (1 - fee)
                trades.append({"sym": cols[j], "setup": s["name"], "signal_date": dates[ei], "entry_date": dates[ei], "entry": ep,
                               "exit_date": dates[i], "exit": float(x), "days": i - ei, "ret_pct": ((x * (1 - fee)) / (ep * (1 + fee)) - 1) * 100,
                               "exit_code": "rebalance", "exit_why": f"dropped out of the top {rot['top']} at the rebalance", "why": why(ei, j),
                               "stop0": None, "tgt": None, "r": None})
            slot = value / rot["top"]
            for j in want:
                if j in hold:
                    continue
                spend = min(slot, cash)
                if spend <= 1e-9:
                    break
                ep = px[i, j]
                hold[j] = [spend * (1 - fee) / ep, i, float(ep), spend]
                cash -= spend
            book.append({"date": dates[i], "picks": [cols[j] for j in want]})
        eq.append(cash + sum(q * px[i, j] for j, (q, *_ ) in hold.items()))
        inv.append(1 - cash / eq[-1] if eq[-1] > 0 else 0)
    last = len(idx) - 1
    active = [{"sym": cols[j], "setup": s["name"], "signal_date": dates[ei], "entry_date": dates[ei], "entry": ep, "last": float(px[last, j]),
               "days": last - ei, "ret_pct": (px[last, j] / ep - 1) * 100, "stop": None, "tgt": None, "r": None, "why": why(ei, j)}
              for j, (q, ei, ep, cost) in hold.items()]
    now = [{"sym": cols[j], "setup": s["name"], "date": dates[last], "close": float(px[last, j]), "rank": float(rank[last, j]),
            "stop": None, "tgt": None, "risk_pct": None, "why": why(last, j)} for j in picks(last)]
    e = pd.Series(eq, index=idx[i0:])
    port = {"every": rot["every"], "top": rot["top"], "rebalances": book[-60:][::-1], **_curve_stats(e),
            "exposure_pct": float(np.mean(inv) * 100) if inv else None}
    _add_bench(port, e, bench)
    for t in trades + active + now:
        for k, v in t.items():
            if isinstance(v, np.generic):
                t[k] = v.item()
            if isinstance(t[k], float) and not np.isfinite(t[k]):
                t[k] = None
    return {"trades": trades, "active": active, "signals": now, "portfolio": port}


def portfolio(p: Panel, trades: list, active: list, start=None, bench: pd.Series | None = None, slots: int = 10) -> dict:
    """The backtest's trades as one account: equity split into `slots` equal parts, a signal is taken only while a slot is
    free (same-day signals in stock order), each position marked to market at the close, closed at the trade's own exit
    (its return already net of costs). Gives a growth curve to set against the Nifty 50."""
    close = p.f["close"].ffill()
    idx, cols = close.index, list(close.columns)
    intraday = bool(((idx.hour != 0) | (idx.minute != 0)).any())
    keys = idx.strftime("%Y-%m-%d %H:%M" if intraday else "%Y-%m-%d")
    at = {k: i for i, k in enumerate(keys)}
    col = {c: j for j, c in enumerate(cols)}
    px = close.values
    i0 = int(np.searchsorted(idx.values, np.datetime64(start))) if start is not None else 0
    last = len(idx) - 1
    ins: dict[int, list] = {}
    for t in list(trades) + list(active):
        i, j = at.get(str(t["entry_date"])), col.get(t["sym"])
        if i is None or j is None or i < i0:
            continue
        x = at.get(str(t.get("exit_date") or "")) if t.get("exit_date") else last + 1
        if x is None:
            continue
        ins.setdefault(i, []).append((t["sym"], j, x, float(t["entry"]), t.get("ret_pct") if t.get("exit_date") else None))
    cash, hold, eq, taken, skipped, used, inv = 1.0, [], [], 0, 0, 0, []
    for i in range(i0, last + 1):
        keep = []
        for h in hold:                                    # h: [alloc, entry_px, j, exit_i, ret]
            if h[3] == i:
                cash += h[0] * (1 + (h[4] or 0) / 100)
            else:
                keep.append(h)
        hold = keep
        value = cash + sum(h[0] * px[i, h[2]] / h[1] for h in hold if np.isfinite(px[i, h[2]]))
        for sym, j, x, ep, ret in sorted(ins.get(i, [])):
            if len(hold) >= slots or x <= i:
                skipped += 1
                continue
            alloc = min(value / slots, cash)
            if alloc <= 1e-9:
                skipped += 1
                continue
            cash -= alloc
            hold.append([alloc, ep, j, x, ret])
            taken += 1
        used = max(used, len(hold))
        eq.append(cash + sum(h[0] * px[i, h[2]] / h[1] for h in hold if np.isfinite(px[i, h[2]])))
        inv.append(1 - cash / eq[-1] if eq[-1] > 0 else 0)
    e = pd.Series(eq, index=idx[i0:])
    port = {"every": None, "top": slots, "slots": slots, "taken": taken, "skipped": skipped, "rebalances": [], **_curve_stats(e),
            "exposure_pct": float(np.mean(inv) * 100) if inv else None}
    _add_bench(port, e, bench)
    return port


def _add_bench(port: dict, e: pd.Series, bench: pd.Series | None):
    """The Nifty's own figures over the same span, and the strategy's beta, alpha and correlation against it."""
    if bench is None or not len(bench.dropna()) or not len(e):
        return
    b = bench.reindex(e.index, method="ffill").dropna()
    if len(b) <= 2:
        return
    port["bench"] = _curve_stats(b / b.iloc[0])
    r = pd.concat([e.pct_change(), b.pct_change()], axis=1).dropna()
    if len(r) > 10 and r.iloc[:, 1].var() > 0:
        yrs = max((e.index[-1] - e.index[0]).days / 365.25, 1 / 52)
        per = len(e) / yrs
        beta = float(r.iloc[:, 0].cov(r.iloc[:, 1]) / r.iloc[:, 1].var())
        port["beta"] = beta
        port["alpha_pct"] = float((r.iloc[:, 0].mean() - beta * r.iloc[:, 1].mean()) * per * 100)
        port["corr"] = float(r.iloc[:, 0].corr(r.iloc[:, 1]))


def _curve_stats(e: pd.Series) -> dict:
    e = e[e > 0]
    if len(e) < 3:
        return {}
    yrs = max((e.index[-1] - e.index[0]).days / 365.25, 1 / 52)
    r = e.pct_change().dropna()
    per = len(e) / yrs
    step = max(1, len(e) // 300)
    pts = e.iloc[::step]
    if pts.index[-1] != e.index[-1]:
        pts = pd.concat([pts, e.iloc[-1:]])
    dd = e / e.cummax() - 1
    trough = dd.idxmin()
    peak = e.loc[:trough].idxmax()
    after = e.loc[trough:]
    rec = after[after >= e.loc[peak]]
    longest, start = 0, None                   # longest time below an earlier high, in calendar days
    for d, v in dd.items():
        if v < 0 and start is None:
            start = d
        elif v >= 0 and start is not None:
            longest, start = max(longest, (d - start).days), None
    if start is not None:
        longest = max(longest, (e.index[-1] - start).days)
    down = np.sqrt((np.minimum(r, 0) ** 2).mean())
    cagr = ((e.iloc[-1] / e.iloc[0]) ** (1 / yrs) - 1) * 100
    maxdd = dd.min() * 100
    day = lambda d: d.strftime("%Y-%m-%d")
    ye = e.groupby(e.index.year).last()
    ys = pd.concat([pd.Series([e.iloc[0]], index=[ye.index[0] - 1]), ye])
    me = e.groupby([e.index.year, e.index.month]).last()
    mr = (pd.concat([pd.Series([e.iloc[0]]), pd.Series(me.values)]).pct_change().dropna())
    return {"total_pct": float((e.iloc[-1] / e.iloc[0] - 1) * 100), "cagr_pct": float(cagr),
            "maxdd_pct": float(maxdd), "sharpe": float(r.mean() / r.std() * np.sqrt(per)) if r.std() > 0 else 0.0,
            "sortino": float(r.mean() / down * np.sqrt(per)) if down > 0 else None,
            "calmar": float(cagr / -maxdd) if maxdd < 0 else None, "vol_pct": float(r.std() * np.sqrt(per) * 100),
            "dd_peak": day(peak), "dd_trough": day(trough), "dd_recovered": day(rec.index[0]) if len(rec) else None,
            "dd_longest_days": int(longest), "dd_now_pct": float(dd.iloc[-1] * 100),
            "months_up_pct": float((mr > 0).mean() * 100) if len(mr) else None,
            "best_month_pct": float(mr.max() * 100) if len(mr) else None, "worst_month_pct": float(mr.min() * 100) if len(mr) else None,
            "years_ret": [[int(y), round(float(v * 100), 2)] for y, v in ys.pct_change().dropna().items()],
            "years": round(yrs, 2), "curve": [[day(d), round(float(v / e.iloc[0]), 4)] for d, v in pts.items()],
            "dd_curve": [[day(d), round(float(dd.loc[d] * 100), 2)] for d in pts.index]}


# ---------- plain English -> spec, offline ----------
def from_text(text: str) -> dict:
    """Read a plain-English setup with the built-in phrase reader (nlparse.py); no network, no model."""
    import nlparse
    return nlparse.parse(text)
