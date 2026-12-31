"""Practice screen (/practice): search an instrument, load its chart on any timeframe, mark where you would have bought and sold,
and turn those marks into a rule in the strategy builder's language. Training only: nothing is ordered or simulated as real.

Instruments: Upstox's public instrument files (NSE and BSE), read once a day and cached on the volume: NSE stocks, NSE and BSE
indices, and live futures and options (expired contracts are not in those files).
Candles: the history database first (NSE stocks and indices: daily, 1-hour and 15-minute, split-adjusted), topped up from Upstox
for the latest days; everything else straight from Upstox's historical-candle API (needs the day's login), cached for a while.
Analysis: about 70 ready-made conditions (trend, momentum, breakouts, volume, Bollinger, candles) are checked at every marked
candle and on all candles; those true at most marks but uncommon overall explain the marks, and a greedy search combines them into
the entry (and exit) rule that fires closest to the marks. The rule is then backtested on the same chart.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd

import strategy as st
from strategy import C, E, V

log = logging.getLogger("practice")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# timeframe -> (Upstox unit, interval, days per request, first date Upstox has)
TF = {"1m": ("minutes", 1, 28), "3m": ("minutes", 3, 28), "5m": ("minutes", 5, 28), "10m": ("minutes", 10, 28), "15m": ("minutes", 15, 28),
      "30m": ("minutes", 30, 88), "1h": ("hours", 1, 88), "2h": ("hours", 2, 88), "4h": ("hours", 4, 88),
      "day": ("days", 1, 3600), "week": ("weeks", 1, 36500), "month": ("months", 1, 36500)}
FIRST = {"minutes": dt.date(2022, 1, 1), "hours": dt.date(2022, 1, 1), "days": dt.date(2000, 1, 1), "weeks": dt.date(2000, 1, 1), "months": dt.date(2000, 1, 1)}
INTRADAY = {k for k, v in TF.items() if v[0] in ("minutes", "hours")}
UNIT_WORD = {"day": "day", "week": "week", "month": "month"}
MAX_REQ = 60
MAX_BARS = 60000
KINDS = ("index", "stock", "future", "option")


# ---------- instruments ----------
IDX_BY_KEY = {"NSE_INDEX|Nifty 50": "NIFTY", "NSE_INDEX|Nifty Bank": "BANKNIFTY", "NSE_INDEX|Nifty Fin Service": "FINNIFTY",
              "NSE_INDEX|NIFTY MID SELECT": "MIDCPNIFTY", "NSE_INDEX|Nifty Next 50": "NIFTYNXT50", "BSE_INDEX|SENSEX": "SENSEX",
              "BSE_INDEX|BANKEX": "BANKEX", "BSE_INDEX|SNSX50": "SENSEX50"}


class Instruments:
    def __init__(self, data: Path):
        self.data = data
        self.rows: list[tuple] = []        # (label, kind, key, exch, und, expiry_ms, strike, opt, lot, name, hay, atm_dist)
        self.day = None
        self.state = "empty"
        self.note = ""
        self.lock = threading.Lock()

    def ensure(self):
        today = dt.datetime.now(IST).date().isoformat()
        with self.lock:
            if self.day == today or self.state == "loading":
                return
            self.state = "loading"
        threading.Thread(target=self._load, args=(today,), daemon=True, name="instruments").start()

    def _load(self, today: str):
        path = self.data / f"instruments_{today}.json.gz"
        try:
            if path.exists():
                raw = json.loads(gzip.decompress(path.read_bytes()))
            else:
                raw = self._download()
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(gzip.compress(json.dumps(raw).encode(), 6))
                tmp.replace(path)
                for old in self.data.glob("instruments_*.json.gz"):
                    if old != path:
                        old.unlink(missing_ok=True)
            self.rows = self._index(raw)
            self.day, self.state, self.note = today, "ready", f"{len(self.rows):,} instruments"
        except Exception as e:
            log.exception("instruments")
            self.state, self.note = "failed", str(e)[:200]

    @staticmethod
    def _download() -> list[list]:
        from universe import _rows
        now_ms = time.time() * 1000 - 86400000
        out = []
        for exch in ("NSE", "BSE"):
            for x in _rows(exch):
                seg, typ, key = x.get("segment"), x.get("instrument_type"), x.get("instrument_key")
                if not key:
                    continue
                if seg == "NSE_EQ" and typ == "EQ":
                    out.append([x.get("trading_symbol") or key, "stock", key, exch, x.get("trading_symbol") or "", 0, 0, "", 0, x.get("name") or ""])
                elif seg in ("NSE_INDEX", "BSE_INDEX"):
                    out.append([x.get("trading_symbol") or x.get("name") or key, "index", key, exch, x.get("name") or "", 0, 0, "", 0, x.get("name") or ""])
                elif seg in ("NSE_FO", "BSE_FO") and typ in ("CE", "PE", "FUT") and (x.get("expiry") or 0) >= now_ms:
                    und = x.get("underlying_symbol") or x.get("name") or ""
                    und = IDX_BY_KEY.get(x.get("underlying_key") or "", und)   # e.g. Sensex options are named SENSEX whatever the file calls them
                    out.append([x.get("trading_symbol") or key, "option" if typ != "FUT" else "future", key, exch, und, int(x.get("expiry") or 0),
                                float(x.get("strike_price") or 0), typ if typ != "FUT" else "", int(x.get("lot_size") or 0), x.get("name") or ""])
        return out

    @staticmethod
    def _index(raw: list[list]) -> list[tuple]:
        mid: dict[tuple, float] = {}
        strikes: dict[tuple, list] = {}
        for r in raw:
            if r[1] == "option":
                strikes.setdefault((r[4], r[5]), []).append(r[6])
        for k, v in strikes.items():
            v.sort()
            mid[k] = v[len(v) // 2]                # the middle strike: close to the money for a listed chain
        out = []
        for r in raw:
            label, kind, key, exch, und, exp, strike, opt, lot, name = r
            when = dt.datetime.fromtimestamp(exp / 1000, IST).strftime("%d %b %Y").upper() if exp else ""
            hay = f" {label} {name} {und} {when} {opt} {strike:g} ".upper() if kind in ("option", "future") else f" {label} {name} ".upper()
            atm = abs(strike - mid.get((und, exp), strike)) / max(mid.get((und, exp), 1), 1) if kind == "option" else 0
            out.append((label, kind, key, exch, und, exp, strike, opt, lot, name, hay, atm))
        return out

    def search(self, q: str, kinds: set | None = None, limit: int = 60) -> dict:
        self.ensure()
        if self.state != "ready":
            return {"state": self.state, "note": self.note or "Reading the instrument list from Upstox (about a minute, once a day)", "items": []}
        toks = q.upper().replace(",", " ").split()
        if not toks:
            return {"state": "ready", "items": []}
        qq = " ".join(toks)
        hits = []
        for r in self.rows:
            if kinds and r[1] not in kinds:
                continue
            hay = r[10]
            if all(t in hay for t in toks):
                lab = r[0].upper()
                if r[1] in ("stock", "index"):       # the stock or index itself before its futures and options
                    rank = 0 if lab == qq or r[9].upper() == qq else 1 if lab.startswith(toks[0]) or r[9].upper().startswith(toks[0]) else 3
                else:
                    rank = 2 if r[4].upper() == toks[0] else 4
                hits.append((rank, KINDS.index(r[1]), r[5], r[11], r[6], r))
                if len(hits) > 20000:
                    break
        hits.sort(key=lambda h: h[:5])
        items = [{"label": r[0], "kind": r[1], "key": r[2], "exch": r[3], "und": r[4], "name": r[9], "lot": r[8] or None,
                  "expiry": dt.datetime.fromtimestamp(r[5] / 1000, IST).strftime("%Y-%m-%d") if r[5] else None,
                  "strike": r[6] or None, "opt": r[7] or None} for *_, r in hits[:limit]]
        return {"state": "ready", "items": items, "more": max(0, len(hits) - limit)}


# ---------- candles ----------
def _ts(s: str, tf: str) -> str:
    """Upstox '2026-12-14T09:15:00+05:30' -> '2026-12-14 09:15' (IST wall clock) or '2026-12-14' for daily and longer."""
    if tf in INTRADAY:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo:
            d = d.astimezone(IST)
        return d.strftime("%Y-%m-%d %H:%M")
    return s[:10]


class Candles:
    def __init__(self, hist, rest_fn):
        self.hist = hist                    # datastore.Store
        self.rest_fn = rest_fn              # -> Rest or None
        self.cache: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def _api(self, key: str, tf: str, frm: dt.date, to: dt.date, budget: list) -> list[list]:
        rest = self.rest_fn()
        if not rest:
            raise PermissionError("Log in to Upstox first (charts that are not in the history database come from Upstox)")
        unit, n, span = TF[tf]
        k = quote(key, safe="")
        frm = max(frm, FIRST[unit])
        out, b, empty = [], to, 0
        while b >= frm:
            a = max(frm, b - dt.timedelta(days=span - 1))
            if budget[0] <= 0:
                raise ValueError("That range needs too many requests to Upstox for this timeframe; pick a shorter duration")
            budget[0] -= 1
            j = rest.get(f"/v3/historical-candle/{k}/{unit}/{n}/{b.isoformat()}/{a.isoformat()}")
            c = (j.get("data") or {}).get("candles") or []
            if not c:
                empty += 1
                if empty >= 2:
                    break                    # before the listing
            else:
                empty = 0
                out += c
            b = a - dt.timedelta(days=1)
            time.sleep(0.12)
        today = dt.datetime.now(IST).date()
        if to >= today and unit in ("minutes", "hours", "days") and budget[0] > 0:
            budget[0] -= 1
            try:
                j = rest.get(f"/v3/historical-candle/intraday/{k}/{unit}/{n}")
                out += (j.get("data") or {}).get("candles") or []
            except Exception as e:                 # before the open, or a holiday
                log.info("intraday %s %s: %s", key, tf, e)
        rows = {}
        for x in out:
            try:
                rows[_ts(x[0], tf)] = [_ts(x[0], tf), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5] or 0)]
            except (TypeError, ValueError, IndexError):
                continue
        return [rows[t] for t in sorted(rows)]

    def _db_sym(self, key: str) -> str | None:
        try:
            with self.hist.lock:
                r = self.hist.db.execute("SELECT sym FROM symbols WHERE market='nse' AND key=?", (key,)).fetchone()
            return r[0] if r else None
        except Exception:
            return None

    def get(self, key: str, tf: str, frm: dt.date, to: dt.date) -> tuple[list[list], str]:
        if tf not in TF:
            raise ValueError("Unknown timeframe")
        if frm > to:
            raise ValueError('"From" is after "To"')
        today = dt.datetime.now(IST).date()
        ck = (key, tf, frm, to)
        with self.lock:
            hit = self.cache.get(ck)
            if hit and time.time() - hit[2] < (300 if to >= today else 6 * 3600):
                self.cache.move_to_end(ck)
                return hit[0], hit[1]
        budget = [MAX_REQ]
        rows, src = None, "Upstox"
        sym = self._db_sym(key)
        dbiv = {"day": "day", "week": "day", "month": "day", "15m": "15m", "1h": "60m"}.get(tf)
        if sym and dbiv:
            got = self.hist.rows("nse", dbiv, sym, since=frm.isoformat(), until=(to + dt.timedelta(days=1)).isoformat(), adjust=True)
            got = [r for r in got if r[0][:10] <= to.isoformat()]
            if got:
                last = dt.date.fromisoformat(got[-1][0][:10])
                src = "history database"
                if last < to:                         # the days since the evening update
                    top_tf = "day" if dbiv == "day" else tf
                    try:
                        extra = self._api(key, top_tf, last, to, budget)
                        have = {r[0] for r in got}
                        got += [r for r in extra if r[0] > got[-1][0] and r[0] not in have]
                        src += " + Upstox"
                    except PermissionError:
                        src += " (not logged in to Upstox: the latest days may be missing)"
                rows = st.resample(got, tf) if tf in ("week", "month") else got
        if rows is None:
            rows = self._api(key, tf, frm, to, budget)
        rows = [r for r in rows if r[4] > 0][-MAX_BARS:]
        with self.lock:
            self.cache[ck] = (rows, src, time.time())
            while len(self.cache) > 40:
                self.cache.popitem(last=False)
        return rows, src


# ---------- indicators for the chart ----------
def panel(rows: list[list]) -> st.Panel:
    return st.Panel({"X": rows})


def _col(df) -> np.ndarray:
    return df["X"].to_numpy(dtype=float) if isinstance(df, pd.DataFrame) else np.asarray(df, dtype=float)


def overlays(p: st.Panel) -> dict:
    def r(a, d=2):
        return [None if not np.isfinite(x) else round(float(x), d) for x in a]
    vol = _col(p.f["volume"])
    avg = _col(p.ind(E("avg_volume", 20, shift=1)))
    with np.errstate(divide="ignore", invalid="ignore"):
        volx = np.where(avg > 0, vol / avg, np.nan)
    return {"sma20": r(_col(p.ind(E("sma", 20)))), "sma50": r(_col(p.ind(E("sma", 50)))), "sma200": r(_col(p.ind(E("sma", 200)))),
            "ema9": r(_col(p.ind(E("ema", 9)))), "ema21": r(_col(p.ind(E("ema", 21)))),
            "bbu": r(_col(p.ind(E("bb_upper", 20, k=2)))), "bbl": r(_col(p.ind(E("bb_lower", 20, k=2)))),
            "rsi": r(_col(p.ind(E("rsi", 14))), 1), "macdh": r(_col(p.ind(E("macd_hist")))), "adx": r(_col(p.ind(E("adx", 14))), 1),
            "volx": r(volx)}


# ---------- candidate conditions ----------
def candidates() -> list[dict]:
    """Conditions in the builder's language. kind 'event' (a crossing or breakout on one candle) may be allowed a few candles of slack."""
    L = []

    def add(tag, c, kind="state"):
        L.append({"tag": tag, "cond": c, "kind": kind})
    for n in (10, 20, 50, 100, 200):
        add(f"above_sma{n}", C(E("close"), ">", E("sma", n)))
        add(f"below_sma{n}", C(E("close"), "<", E("sma", n)))
    for n in (9, 21, 50):
        add(f"above_ema{n}", C(E("close"), ">", E("ema", n)))
        add(f"below_ema{n}", C(E("close"), "<", E("ema", n)))
    for n in (20, 50, 200):
        add(f"x_up_sma{n}", C(E("close"), "crosses_above", E("sma", n)), "event")
        add(f"x_dn_sma{n}", C(E("close"), "crosses_below", E("sma", n)), "event")
    add("x_up_ema21", C(E("close"), "crosses_above", E("ema", 21)), "event")
    add("x_dn_ema21", C(E("close"), "crosses_below", E("ema", 21)), "event")
    add("ema9_gt_21", C(E("ema", 9), ">", E("ema", 21)))
    add("ema9_lt_21", C(E("ema", 9), "<", E("ema", 21)))
    add("ema9_x_up_21", C(E("ema", 9), "crosses_above", E("ema", 21)), "event")
    add("ema9_x_dn_21", C(E("ema", 9), "crosses_below", E("ema", 21)), "event")
    add("sma20_gt_50", C(E("sma", 20), ">", E("sma", 50)))
    add("sma50_gt_200", C(E("sma", 50), ">", E("sma", 200)))
    add("sma50_lt_200", C(E("sma", 50), "<", E("sma", 200)))
    add("sma50_rising", C(E("sma", 50), ">", E("sma", 50, shift=5)))
    add("sma50_falling", C(E("sma", 50), "<", E("sma", 50, shift=5)))
    for v in (30, 40):
        add(f"rsi_lt{v}", C(E("rsi", 14), "<", V(v)))
    for v in (50, 60, 70):
        add(f"rsi_gt{v}", C(E("rsi", 14), ">", V(v)))
    add("rsi_x_up30", C(E("rsi", 14), "crosses_above", V(30)), "event")
    add("rsi_x_up50", C(E("rsi", 14), "crosses_above", V(50)), "event")
    add("rsi_x_dn70", C(E("rsi", 14), "crosses_below", V(70)), "event")
    add("rsi_x_dn50", C(E("rsi", 14), "crosses_below", V(50)), "event")
    add("macdh_gt0", C(E("macd_hist"), ">", V(0)))
    add("macdh_lt0", C(E("macd_hist"), "<", V(0)))
    add("macd_x_up", C(E("macd"), "crosses_above", E("macd_signal")), "event")
    add("macd_x_dn", C(E("macd"), "crosses_below", E("macd_signal")), "event")
    add("macd_gt0", C(E("macd"), ">", V(0)))
    add("macdh_rising", C(E("macd_hist"), ">", E("macd_hist", shift=1)))
    add("macdh_falling", C(E("macd_hist"), "<", E("macd_hist", shift=1)))
    add("adx_gt20", C(E("adx", 14), ">", V(20)))
    add("adx_gt25", C(E("adx", 14), ">", V(25)))
    add("adx_lt20", C(E("adx", 14), "<", V(20)))
    add("stoch_lt20", C(E("stoch_k", 14), "<", V(20)))
    add("stoch_gt80", C(E("stoch_k", 14), ">", V(80)))
    add("stoch_x_up20", C(E("stoch_k", 14), "crosses_above", V(20)), "event")
    add("stoch_x_dn80", C(E("stoch_k", 14), "crosses_below", V(80)), "event")
    for n in (10, 20, 55):
        add(f"break_hi{n}", C(E("close"), ">", E("highest", n, "high", shift=1)), "event")
        add(f"break_lo{n}", C(E("close"), "<", E("lowest", n, "low", shift=1)), "event")
    add("near_hi252", C(E("close"), ">=", E("highest", 252, "high", mult=0.95)))
    add("near_lo252", C(E("close"), "<=", E("lowest", 252, "low", mult=1.10)))
    add("vol_1_5x", C(E("volume"), ">", E("avg_volume", 20, shift=1, mult=1.5)))
    add("vol_2x", C(E("volume"), ">", E("avg_volume", 20, shift=1, mult=2)))
    add("vol_low", C(E("volume"), "<", E("avg_volume", 20, shift=1, mult=0.7)))
    add("below_bbl", C(E("close"), "<", E("bb_lower", 20, k=2)))
    add("above_bbu", C(E("close"), ">", E("bb_upper", 20, k=2)))
    add("bbl_x_up", C(E("close"), "crosses_above", E("bb_lower", 20, k=2)), "event")
    add("bbu_x_dn", C(E("close"), "crosses_below", E("bb_upper", 20, k=2)), "event")
    add("above_bbm", C(E("close"), ">", E("bb_mid", 20)))
    add("below_bbm", C(E("close"), "<", E("bb_mid", 20)))
    add("roc10_gt5", C(E("roc", 10), ">", V(5)))
    add("roc10_lt_5", C(E("roc", 10), "<", V(-5)))
    add("roc20_gt10", C(E("roc", 20), ">", V(10)))
    add("up_day2", C(E("day_change"), ">", V(2)))
    add("down_day2", C(E("day_change"), "<", V(-2)))
    add("gap_up1", C(E("gap"), ">", V(1)))
    add("gap_dn1", C(E("gap"), "<", V(-1)))
    add("green", C(E("close"), ">", E("open")))
    add("red", C(E("close"), "<", E("open")))
    add("close_gt_prev_high", C(E("close"), ">", E("high", shift=1)), "event")
    add("close_lt_prev_low", C(E("close"), "<", E("low", shift=1)), "event")
    add("dip_ema20", C(E("lowest", 3, "low"), "<=", E("ema", 20, mult=1.01)))
    add("dip_sma50", C(E("lowest", 3, "low"), "<=", E("sma", 50, mult=1.01)))
    return L


def _words(text: str, tf: str) -> str:
    if tf == "day":
        return text
    one, many = (UNIT_WORD[tf], UNIT_WORD[tf] + "s") if tf in UNIT_WORD else ("candle", "candles")
    return (text.replace("-day ", f"-{one} ").replace(" sessions ago", f" {many} ago").replace(" sessions", f" {many}")
            .replace("yesterday", f"previous {one}").replace("day's change", f"{one}'s change"))


def _near(edges: np.ndarray, marks: list[int], w: int) -> tuple[int, int]:
    """(marks with an edge within w candles, edges within w candles of a mark)"""
    pos = np.flatnonzero(edges)
    if not len(pos) or not marks:
        return 0, 0
    m = np.array(sorted(marks))

    def hits(a, b):                      # how many of a have one of b (sorted) within w
        k = np.searchsorted(b, a)
        lo = np.abs(a - b[np.clip(k - 1, 0, len(b) - 1)])
        hi = np.abs(b[np.clip(k, 0, len(b) - 1)] - a)
        return int((np.minimum(lo, hi) <= w).sum())
    return hits(m, pos), hits(pos, m)


def _f1(edges, marks, w):
    gm, ge = _near(edges, marks, w)
    n = int(edges.sum())
    if not n or not gm:
        return 0.0, 0.0, 0.0
    rec, prec = gm / len(marks), ge / n
    return 2 * rec * prec / (rec + prec), rec, prec


def _edges(b: np.ndarray) -> np.ndarray:
    prev = np.concatenate([[False], b[:-1]])
    return b & ~prev


def _slack(b: np.ndarray, k: int) -> np.ndarray:
    out = b.copy()
    for s in range(1, k + 1):
        out[s:] |= b[:-s]
    return out


def _slack_conds(c: dict, k: int) -> list[dict]:
    """The same condition on this candle or up to k candles before, as entry_any items."""
    out = []
    for s in range(k + 1):
        x = json.loads(json.dumps(c))
        if s:
            for side in ("left", "right"):
                if x[side]["ind"] != "value":
                    x[side]["shift"] = int(x[side].get("shift") or 0) + s
        out.append(x)
    return out


def analyze(rows: list[list], tf: str, marks: list[dict], label: str = "") -> dict:
    if len(rows) < 30:
        raise ValueError("Load at least 30 candles")
    times = [r[0] for r in rows]
    pos = {t: i for i, t in enumerate(times)}
    buys, sells = [], []
    for m in marks:
        t = str(m.get("time", ""))
        i = pos.get(t)
        if i is None:                                   # the candle at or before the mark
            i = int(np.searchsorted(times, t, side="right")) - 1
        if i < 0:
            continue
        (buys if m.get("side") == "buy" else sells).append(i)
    buys, sells = sorted(set(buys)), sorted(set(sells))
    if len(buys) < 2:
        raise ValueError("Mark at least 2 buys (3 or more give a better rule)")
    p = panel(rows)
    n = len(rows)
    warm = min(n - 1, 20)
    W = 2 if tf not in ("week", "month") else 1
    cands = candidates()
    for c in cands:
        b = _col(p.cond(c["cond"])).astype(bool)
        c["b"] = b
        c["text"] = _words(st.describe_cond(c["cond"]), tf)
        c["base"] = float(b[warm:].mean()) if n > warm else 0.0
        c["valid"] = bool(np.isfinite(_col(p.ind(c["cond"]["left"]))[warm:]).any() and
                          (c["cond"]["right"]["ind"] == "value" or np.isfinite(_col(p.ind(c["cond"]["right"]))[warm:]).any()))

    def traits(marks_i):
        out = []
        for c in cands:
            if not c["valid"] or not marks_i:
                continue
            b = _slack(c["b"], W) if c["kind"] == "event" else c["b"]
            base = float(b[warm:].mean())
            hit = float(np.mean([b[i] for i in marks_i]))
            lift = hit / base if base > 0 else (9.9 if hit else 0)
            out.append({"tag": c["tag"], "text": c["text"] + (f" (within {W} candles)" if c["kind"] == "event" else ""), "hits": int(round(hit * len(marks_i))),
                        "of": len(marks_i), "hit_pct": hit * 100, "base_pct": base * 100, "lift": round(lift, 2), "kind": c["kind"]})
        out.sort(key=lambda x: (-(x["hit_pct"] >= 50), -x["lift"] * min(1, x["hit_pct"] / 100) ** 2, -x["hit_pct"]))
        return [x for x in out if x["hit_pct"] >= 50 and x["lift"] >= 1.15][:14]

    # ---- entry: greedy AND of conditions that fire closest to the buys
    pool = [c for c in cands if c["valid"] and c["base"] < 0.9]
    for c in pool:
        c["bw"] = _slack(c["b"], W) if c["kind"] == "event" else c["b"]
        c["hit"] = float(np.mean([c["bw"][i] for i in buys]))
    pool = [c for c in pool if c["hit"] >= 0.5]
    chosen, cur, best, used_event = [], np.ones(n, bool), (0.0, 0.0, 0.0), False
    cur[:warm] = False
    for _ in range(5):
        top = None
        for c in pool:
            if c in chosen or (c["kind"] == "event" and used_event):
                continue
            b = cur & c["bw"]
            f = _f1(_edges(b), buys, W)
            if f[0] > best[0] + (0.0 if not chosen else 0.05) and (top is None or f[0] > top[1][0]):
                top = (c, f)
        if not top:
            break
        chosen.append(top[0])
        best = top[1]
        cur = cur & top[0]["bw"]
        used_event = used_event or top[0]["kind"] == "event"
    if not chosen:
        raise ValueError("No combination of the usual indicators lines up with these buys; try more marks or another timeframe")
    entry_all = [c["cond"] for c in chosen if c["kind"] != "event"]
    entry_any = [x for c in chosen if c["kind"] == "event" for x in _slack_conds(c["cond"], W)]
    if not entry_all:                                   # the builder needs one entry_all condition
        ev = next(c for c in chosen if c["kind"] == "event")
        entry_all, entry_any = [ev["cond"]], []

    # ---- your trades: each buy closed by the next sell
    c_, h_, l_ = (np.array([r[k] for r in rows], float) for k in (4, 2, 3))
    pairs = []
    for bi in buys:
        nxt = [s for s in sells if s > bi]
        if nxt:
            si = nxt[0]
            pairs.append({"buy": times[bi], "sell": times[si], "bars": si - bi, "ret_pct": (c_[si] / c_[bi] - 1) * 100,
                          "mae_pct": (l_[bi + 1:si + 1].min() / c_[bi] - 1) * 100 if si > bi else 0.0,
                          "mfe_pct": (h_[bi + 1:si + 1].max() / c_[bi] - 1) * 100 if si > bi else 0.0})

    # ---- exit: up to 3 conditions (any of them) that fire closest to the sells
    exit_any, exit_f = [], (0.0, 0.0, 0.0)
    if len(sells) >= 2:
        pool2 = [c for c in cands if c["valid"] and c["base"] < 0.6]
        cur2 = np.zeros(n, bool)
        for _ in range(3):
            top = None
            for c in pool2:
                if c["cond"] in exit_any:
                    continue
                f = _f1(_edges(cur2 | c["b"]), sells, W)
                if f[0] > exit_f[0] + (0.0 if not exit_any else 0.05) and (top is None or f[0] > top[1][0]):
                    top = (c, f)
            if not top:
                break
            exit_any.append(top[0]["cond"])
            exit_f = top[1]
            cur2 = cur2 | top[0]["b"]
    unit = "sessions" if tf == "day" else UNIT_WORD.get(tf, "candle") + "s"
    if pairs:
        mae = sorted(-x["mae_pct"] for x in pairs)
        stop = {"type": "pct", "value": round(min(25, max(1, mae[min(len(mae) - 1, int(0.8 * len(mae)))] * 1.25 + 0.5)), 1)}
        hold = max(x["bars"] for x in pairs)
        max_days = int(min(250, max(2, math.ceil(hold * 1.5))))
        rets = sorted(x["ret_pct"] for x in pairs)
        med = rets[len(rets) // 2]
        target = {"type": "pct", "value": round(min(200, max(0.5, med)), 1)} if (not exit_any or exit_f[0] < 0.4) and med > 0.5 else {"type": "none", "value": None}
    else:
        stop, target, max_days = {"type": "atr", "value": 2}, {"type": "atr", "value": 4}, 20
    name = f"Practice {label}"[:60] if label else "Practice rule"
    spec = st.validate({"name": name, "summary": f"Learned from {len(buys)} buy and {len(sells)} sell marks on {label or 'one chart'} ({tf} candles).",
                        "entry_all": entry_all, "entry_any": entry_any, "exit_any": exit_any, "stop": stop, "target": target,
                        "trail_pct": None, "breakeven_atr": None, "max_days": max_days, "unsupported": ""})
    if tf in ("week", "month"):
        spec["bars"] = tf
    # ---- the rule on this chart
    res = st.run(p, spec)
    trades = res["trades"] + res["active"]
    ent_i = [pos[t["entry_date"]] for t in trades if t["entry_date"] in pos]
    caught = [b for b in buys if any(abs(e - b) <= W for e in ent_i)]
    near = [e for e in ent_i if any(abs(e - b) <= W for b in buys)]
    stt = st.stats(res["trades"])

    # ---- each mark: the numbers on that candle
    ov = overlays(p)
    hi20 = _col(p.ind(E("highest", 20, "high", shift=1)))
    roc10 = _col(p.ind(E("roc", 10)))

    def snap(i, side):
        def pct(a, b):
            return None if a is None or b is None or not b else round((a / b - 1) * 100, 2)
        cl = c_[i]
        true_tags = [c["text"] for c in sorted(cands, key=lambda c: c["base"]) if c["valid"] and c["b"][i] and c["base"] < 0.5][:6]
        return {"time": times[i], "side": side, "close": round(float(cl), 2), "rsi": ov["rsi"][i], "macdh": ov["macdh"][i], "adx": ov["adx"][i],
                "vs_sma20": pct(cl, ov["sma20"][i]), "vs_sma50": pct(cl, ov["sma50"][i]), "vs_sma200": pct(cl, ov["sma200"][i]),
                "ema9_vs_21": pct(ov["ema9"][i], ov["ema21"][i]), "volx": ov["volx"][i],
                "roc10": None if not np.isfinite(roc10[i]) else round(float(roc10[i]), 2),
                "vs_hi20": None if not np.isfinite(hi20[i]) else round(float((cl / hi20[i] - 1) * 100), 2), "true": true_tags}
    snaps = sorted([snap(i, "buy") for i in buys] + [snap(i, "sell") for i in sells], key=lambda x: x["time"])
    for t in trades:
        for k in ("why",):
            t[k] = _words(t.get(k) or "", tf)
    return {"spec": spec, "description": _words(st.describe(spec), tf), "tf": tf, "buys": len(buys), "sells": len(sells),
            "buy_traits": traits(buys), "sell_traits": traits(sells),
            "fit": {"entry_f1": round(best[0], 2), "entry_recall": round(best[1], 2), "entry_precision": round(best[2], 2),
                    "exit_f1": round(exit_f[0], 2), "window": W, "unit": unit},
            "chart": {"trades": trades[-300:], "stats": stt, "caught": len(caught), "near": len(near), "entries": len(ent_i)},
            "pairs": pairs, "marks": snaps,
            "builder_tf": tf if tf in ("day", "week", "month", "15m") else "60m" if tf == "1h" else None}
