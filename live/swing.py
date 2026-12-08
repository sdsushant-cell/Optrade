"""Swing scanner for the Nifty 200: daily-candle setups today, and the same rules replayed over the past.

Rules (long only, cash stocks; India does not allow overnight short positions in the cash market):
  Breakout  close above the highest high of the previous 55 sessions, on at least 1.5x the 20-day average volume,
            in an uptrend (close above the 200-day average, 50-day above 200-day), RSI below 80.
  Pullback  uptrend (close > SMA200, SMA50 > SMA200, EMA20 > SMA50); in the 3 sessions before, price dipped to
            within 1% of the 20-day EMA or RSI fell below 45; today it closes above the previous high and the EMA20,
            with RSI 45-70: the dip is being bought.
Trade plan: buy at the next session's open; stop 2 x ATR(14) below entry; target 4 x ATR above (2R); once the close
is 2 ATR in profit the stop moves to entry; exit at the close after 20 sessions if neither is hit. A gap through the
stop or target fills at the open. If one day's range touches both, the stop is assumed to come first.
Costs: 0.25% of the entry value per round trip (STT on delivery both ways, exchange, stamp duty, GST).
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

from engine import IST

log = logging.getLogger("swing")

N200_URLS = ["https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv",
             "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv"]
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
      "Accept": "text/csv,*/*"}
YEARS = 3                  # history fetched; the first ~200 sessions only warm up the 200-day average
WARM = 200
STOP_ATR, TGT_ATR, BE_ATR, MAX_DAYS, COST_PCT = 2.0, 4.0, 2.0, 20, 0.25
RULES = {"stop_atr": STOP_ATR, "target_atr": TGT_ATR, "breakeven_atr": BE_ATR, "max_days": MAX_DAYS, "cost_pct": COST_PCT}


# ---------- universe ----------
def nifty200(cache: Path) -> tuple[list[dict], str] | None:
    """[{sym, name, isin, industry}] from NSE's published Nifty 200 list, else the last saved copy."""
    for url in N200_URLS:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            rows = _parse_n200(r.text)
            if len(rows) >= 150:
                cache.write_text(r.text, encoding="utf-8")
                return rows, f"NSE's Nifty 200 list ({len(rows)} stocks)"
        except Exception as e:
            log.warning("Nifty 200 list from %s failed: %s", url, e)
    if cache.exists():
        rows = _parse_n200(cache.read_text(encoding="utf-8"))
        if rows:
            when = dt.datetime.fromtimestamp(cache.stat().st_mtime, IST).date().isoformat()
            return rows, f"Nifty 200 list saved on {when} ({len(rows)} stocks)"
    return None


def _parse_n200(text: str) -> list[dict]:
    out = []
    for r in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
        r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
        if r.get("Symbol") and r.get("ISIN Code") and r.get("Series", "EQ") == "EQ":
            out.append({"sym": r["Symbol"], "name": r.get("Company Name") or r["Symbol"], "isin": r["ISIN Code"],
                        "industry": r.get("Industry", ""), "key": "NSE_EQ|" + r["ISIN Code"]})
    return out


# ---------- indicators ----------
def indicators(b: list[list]) -> dict:
    """b: [[date, o, h, l, c, v]] oldest first."""
    n = len(b)
    c = [x[4] for x in b]
    h = [x[2] for x in b]
    l = [x[3] for x in b]
    v = [x[5] for x in b]

    def sma(a, k):
        out, s = [None] * n, 0.0
        for i in range(n):
            s += a[i]
            if i >= k:
                s -= a[i - k]
            if i >= k - 1:
                out[i] = s / k
        return out

    ema = [None] * n
    for i in range(n):
        ema[i] = c[i] if i == 0 else c[i] * 2 / 21 + ema[i - 1] * 19 / 21
    rsi, atr = [None] * n, [None] * n
    ag = al = tr_avg = 0.0
    for i in range(1, n):
        ch = c[i] - c[i - 1]
        tr = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        if i <= 14:
            ag += max(ch, 0) / 14
            al += max(-ch, 0) / 14
            tr_avg += tr / 14
        else:
            ag = (ag * 13 + max(ch, 0)) / 14
            al = (al * 13 + max(-ch, 0)) / 14
            tr_avg = (tr_avg * 13 + tr) / 14
        if i >= 14:
            rsi[i] = 100 - 100 / (1 + ag / al) if al else 100.0
            atr[i] = tr_avg
    hh55 = [None] * n
    for i in range(55, n):
        hh55[i] = max(h[i - 55:i])
    return {"c": c, "h": h, "l": l, "v": v, "o": [x[1] for x in b], "d": [x[0] for x in b],
            "sma50": sma(c, 50), "sma200": sma(c, 200), "ema20": ema, "rsi": rsi, "atr": atr, "vol20": sma(v, 20), "hh55": hh55}


def setup_at(x: dict, i: int) -> tuple[str, str] | None:
    """(setup name, rationale) if a setup closes on bar i."""
    if i < WARM or x["sma200"][i] is None or x["atr"][i] is None or x["rsi"][i] is None:
        return None
    c, s50, s200, e20, r = x["c"][i], x["sma50"][i], x["sma200"][i], x["ema20"][i], x["rsi"][i]
    if not (c > s200 and s50 > s200):
        return None
    trend = f"close {c:,.2f} above the 200-day average {s200:,.2f} with the 50-day {s50:,.2f} above it"
    vavg = x["vol20"][i - 1]
    if x["hh55"][i] and c > x["hh55"][i] and vavg and x["v"][i] >= 1.5 * vavg and r < 80:
        return "Breakout", (f"Closed at {c:,.2f}, above the 55-session high of {x['hh55'][i]:,.2f}, on {x['v'][i] / vavg:.1f}x the 20-day average volume; "
                            f"{trend}; RSI {r:.0f}.")
    if e20 > s50 and c > e20 and c > x["h"][i - 1] and 45 <= r <= 70:
        lows = min(x["l"][i - 3:i])
        e_prev = min(x["ema20"][i - 3:i])
        rmin = min(rr for rr in x["rsi"][i - 3:i] if rr is not None)
        if lows <= e_prev * 1.01 or rmin < 45:
            dip = (f"dipped to {lows:,.2f}, within 1% of the 20-day EMA" if lows <= e_prev * 1.01 else f"RSI dipped to {rmin:.0f}")
            return "Pullback", (f"Uptrend pullback: in the last 3 sessions price {dip}; today it closed at {c:,.2f}, above yesterday's high "
                                f"{x['h'][i - 1]:,.2f} and the 20-day EMA {e20:,.2f}, RSI {r:.0f} turning up; {trend}.")
    return None


def backtest(sym: str, name: str, x: dict) -> tuple[list[dict], dict | None, dict | None]:
    """Closed trades, the still-open trade (if any) and a signal on the last bar (if any)."""
    n = len(x["c"])
    trades, pos = [], None
    for i in range(WARM, n):
        o, h, l, c = x["o"][i], x["h"][i], x["l"][i], x["c"][i]
        if pos and i >= pos["i"]:            # the entry bar itself can hit the stop or target
            pos["days"] += 1
            pos["mfe"] = max(pos["mfe"], h)
            pos["mae"] = min(pos["mae"], l)
            out = None
            if o <= pos["stop"]:
                out = (o, "stop_gap", f"opened at {o:,.2f}, below the {pos['stop']:,.2f} stop")
            elif l <= pos["stop"]:
                out = (pos["stop"], "breakeven" if pos["be"] else "stop", f"low {l:,.2f} hit the {'breakeven ' if pos['be'] else ''}stop {pos['stop']:,.2f}")
            elif o >= pos["tgt"]:
                out = (o, "target_gap", f"opened at {o:,.2f}, above the {pos['tgt']:,.2f} target")
            elif h >= pos["tgt"]:
                out = (pos["tgt"], "target", f"high {h:,.2f} reached the {pos['tgt']:,.2f} target")
            elif pos["days"] >= MAX_DAYS:
                out = (c, "time", f"{MAX_DAYS} sessions without hitting stop or target, closed at {c:,.2f}")
            if out:
                px, code, why = out
                ret = (px / pos["entry"] - 1) * 100 - COST_PCT
                trades.append({**{k: pos[k] for k in ("sym", "name", "setup", "signal_date", "entry_date", "entry", "stop0", "tgt", "atr", "why", "rsi")},
                               "exit_date": x["d"][i], "exit": px, "exit_code": code, "exit_why": why, "days": pos["days"],
                               "ret_pct": ret, "r": (px - pos["entry"]) / (pos["entry"] - pos["stop0"]),
                               "mfe_pct": (pos["mfe"] / pos["entry"] - 1) * 100, "mae_pct": (pos["mae"] / pos["entry"] - 1) * 100})
                pos = None
            elif not pos["be"] and c >= pos["entry"] + BE_ATR * pos["atr"]:
                pos["be"], pos["stop"] = True, pos["entry"]
        if pos:
            continue
        s = setup_at(x, i)
        if not s:
            continue
        a = x["atr"][i]
        if i == n - 1:
            sig = {"sym": sym, "name": name, "setup": s[0], "why": s[1], "date": x["d"][i], "close": c, "atr": a, "rsi": x["rsi"][i],
                   "stop": c - STOP_ATR * a, "tgt": c + TGT_ATR * a, "risk_pct": STOP_ATR * a / c * 100,
                   "volx": x["v"][i] / x["vol20"][i - 1] if x["vol20"][i - 1] else None,
                   "chg_pct": (c / x["c"][i - 1] - 1) * 100, "sma50": x["sma50"][i], "sma200": x["sma200"][i], "ema20": x["ema20"][i]}
            return trades, None, sig
        e = x["o"][i + 1]
        pos = {"sym": sym, "name": name, "setup": s[0], "why": s[1], "signal_date": x["d"][i], "entry_date": x["d"][i + 1], "i": i + 1,
               "entry": e, "stop": e - STOP_ATR * a, "stop0": e - STOP_ATR * a, "tgt": e + TGT_ATR * a, "atr": a, "rsi": x["rsi"][i],
               "days": 0, "be": False, "mfe": e, "mae": e}
    active = None
    if pos:
        last = x["c"][-1]
        active = {k: pos[k] for k in ("sym", "name", "setup", "signal_date", "entry_date", "entry", "stop", "stop0", "tgt", "atr", "why", "days", "be")}
        active.update({"last": last, "ret_pct": (last / pos["entry"] - 1) * 100, "r": (last - pos["entry"]) / (pos["entry"] - pos["stop0"])})
    return trades, active, None


def stats(trades: list[dict]) -> dict:
    n = len(trades)
    if not n:
        return {"n": 0}
    wins = [t for t in trades if t["ret_pct"] > 0]
    gw = sum(t["ret_pct"] for t in wins)
    gl = -sum(t["ret_pct"] for t in trades if t["ret_pct"] <= 0)
    return {"n": n, "win_pct": len(wins) / n * 100, "avg_ret": sum(t["ret_pct"] for t in trades) / n, "avg_r": sum(t["r"] for t in trades) / n,
            "pf": gw / gl if gl else None, "avg_days": sum(t["days"] for t in trades) / n,
            "best": max(t["ret_pct"] for t in trades), "worst": min(t["ret_pct"] for t in trades)}


# ---------- scanner ----------
class Scanner:
    def __init__(self, data: Path, logdir: Path):
        self.data, self.logdir = data, logdir
        self.cache = data / "nifty200.csv"
        self.lock = threading.Lock()
        self.rest = None
        self.fallback = list
        self.universe: list[dict] = []
        self.src = ""
        self.bars: dict[str, list[list]] = {}
        self.hist_date = None
        self.result: dict = {"status": "Waiting for the Upstox login"}
        self.trades: list[dict] = []
        self.charts: dict[str, dict] = {}
        self.status = "Waiting for the Upstox login"
        self.last_full = 0.0
        self.saved_for = None
        self.kick = threading.Event()
        self.thread = None

    def start(self, rest, fallback):
        """Called on every (daily) login with a fresh REST client. fallback() lists stocks to use without the Nifty 200 list."""
        self.rest, self.fallback = rest, fallback
        self.hist_date = None
        if not self.thread:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="swing")
            self.thread.start()
        self.kick.set()

    def rescan(self) -> str | None:
        if not self.rest:
            return "Not logged in to Upstox yet"
        wait = 600 - (time.time() - self.last_full)
        if wait > 0:
            return f"A full rescan ran recently; try again in {int(wait // 60) + 1} min"
        self.hist_date = None
        self.kick.set()
        return None

    def _loop(self):
        while True:
            self.kick.wait(timeout=300)
            self.kick.clear()
            try:
                now = dt.datetime.now(IST)
                if self.hist_date != now.date():
                    self._load_history(now)
                else:
                    m = now.hour * 60 + now.minute
                    if now.weekday() < 5 and 9 * 60 + 15 <= m <= 15 * 60 + 45:
                        self._today_bars(now)
                        self._compute(now)
                self._save_signals(now)
            except Exception as e:
                log.exception("swing scan")
                self.status = f"Scan failed: {e}"
                self.result = {**self.result, "status": self.status}

    def _set(self, s: str):
        self.status = s
        self.result = {**self.result, "status": s}

    def _load_history(self, now: dt.datetime):
        self._set("Loading the Nifty 200 list")
        got = nifty200(self.cache)
        if got:
            self.universe, self.src = got
        else:
            self.universe = self.fallback()
            self.src = f"the {len(self.universe)} most liquid F&O stocks (the Nifty 200 list could not be downloaded)"
        to, frm = now.date().isoformat(), (now.date() - dt.timedelta(days=365 * YEARS + 10)).isoformat()
        bars = {}
        for i, u in enumerate(self.universe):
            self._set(f"Loading daily candles ({i + 1}/{len(self.universe)}: {u['sym']})")
            try:
                j = self.rest.get(f"/v3/historical-candle/{quote(u['key'], safe='')}/days/1/{to}/{frm}")
                rows = [[ts[:10], float(o), float(h), float(l), float(c), float(v)] for ts, o, h, l, c, v, *_ in j.get("data", {}).get("candles", [])]
                rows.reverse()
                if len(rows) > WARM + 10:
                    bars[u["sym"]] = rows
            except Exception as e:
                log.warning("daily candles for %s failed: %s", u["sym"], e)
            time.sleep(0.25)
        self.bars = bars
        self.hist_date = now.date()
        self.last_full = time.time()
        self._today_bars(now)
        self._compute(now)

    def _today_bars(self, now: dt.datetime):
        """Today's open/high/low/last from one batch quote call, as a provisional daily candle."""
        if now.weekday() >= 5 or now.hour * 60 + now.minute < 9 * 60 + 15:
            return
        keys = {u["key"]: u["sym"] for u in self.universe if u["sym"] in self.bars}
        today = now.date().isoformat()
        ks = list(keys)
        for i in range(0, len(ks), 450):
            try:
                j = self.rest.get("/v2/market-quote/quotes?instrument_key=" + ",".join(quote(k, safe="") for k in ks[i:i + 450]))
            except Exception as e:
                log.warning("swing quotes failed: %s", e)
                return
            for q in (j.get("data") or {}).values():
                sym = keys.get(q.get("instrument_token"))
                o = (q.get("ohlc") or {})
                if not sym or not o.get("open") or not q.get("last_price"):
                    continue
                row = [today, float(o["open"]), float(max(o.get("high") or 0, q["last_price"])), float(min(o.get("low") or q["last_price"], q["last_price"])),
                       float(q["last_price"]), float(q.get("volume") or 0)]
                b = self.bars[sym]
                if b[-1][0] == today:
                    b[-1] = row
                elif b[-1][0] < today:
                    b.append(row)

    def _compute(self, now: dt.datetime):
        names = {u["sym"]: u for u in self.universe}
        trades, active, signals, charts = [], [], [], {}
        for sym, b in self.bars.items():
            x = indicators(b)
            tr, act, sig = backtest(sym, names.get(sym, {}).get("name", sym), x)
            trades += tr
            if act:
                active.append(act)
            if sig:
                signals.append(sig)
            k = max(0, len(b) - 260)
            charts[sym] = {"sym": sym, "name": names.get(sym, {}).get("name", sym), "bars": b[k:],
                           "sma50": x["sma50"][k:], "sma200": x["sma200"][k:], "ema20": x["ema20"][k:]}
        by_stock: dict[str, dict] = {}
        for t in trades:
            by_stock.setdefault(t["sym"], {}).setdefault(t["setup"], []).append(t)
        for s in signals + active:
            st = stats(by_stock.get(s["sym"], {}).get(s["setup"], []))
            s["hist"] = st
        signals.sort(key=lambda s: ((s["hist"].get("avg_ret") or -99) if s["hist"].get("n", 0) >= 3 else -50, s["setup"] == "Breakout"), reverse=True)
        active.sort(key=lambda a: a["entry_date"], reverse=True)
        trades.sort(key=lambda t: t["exit_date"], reverse=True)
        setups = {k: stats([t for t in trades if t["setup"] == k]) for k in ("Breakout", "Pullback")}
        setups["All"] = stats(trades)
        last = max((b[-1][0] for b in self.bars.values()), default="")
        live = now.weekday() < 5 and last == now.date().isoformat() and now.hour * 60 + now.minute < 15 * 60 + 30
        first = min((b[WARM][0] for b in self.bars.values() if len(b) > WARM), default="")
        self.status = f"Scanned {len(self.bars)} stocks at {now:%H:%M}"
        with self.lock:
            self.trades, self.charts = trades, charts
            self.result = {"status": self.status, "universe": self.src, "scanned": len(self.bars), "asof": last, "provisional": live,
                           "updated": now.strftime("%Y-%m-%d %H:%M"), "from": first, "signals": signals, "active": active,
                           "setups": setups, "rules": RULES, "ntrades": len(trades)}

    def _save_signals(self, now: dt.datetime):
        """After the close, keep the day's final signals beside the scalper's logs, once per day."""
        r = self.result
        if not r.get("signals") and not r.get("active") or r.get("provisional") or r.get("asof") != now.date().isoformat() or self.saved_for == now.date():
            return
        d = self.logdir / now.date().isoformat()
        d.mkdir(parents=True, exist_ok=True)
        cols = ["date", "sym", "name", "setup", "close", "stop", "tgt", "risk_pct", "atr", "rsi", "volx", "chg_pct", "hist_n", "hist_win_pct", "hist_avg_ret", "why"]
        with open(d / "swing_signals.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for s in r["signals"]:
                h = s.get("hist", {})
                w.writerow({**{k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.items()},
                            "hist_n": h.get("n"), "hist_win_pct": h.get("win_pct"), "hist_avg_ret": h.get("avg_ret")})
        (d / "swing_active.json").write_text(json.dumps(r.get("active", []), default=str, indent=1), encoding="utf-8")
        self.saved_for = now.date()

    # ---------- views ----------
    def summary(self) -> dict:
        with self.lock:
            return self.result

    def past(self) -> list[dict]:
        with self.lock:
            return self.trades

    def chart(self, sym: str) -> dict | None:
        with self.lock:
            c = self.charts.get(sym)
            if not c:
                return None
            first = c["bars"][0][0]
            return {**c, "trades": [t for t in self.trades if t["sym"] == sym and t["exit_date"] >= first],
                    "active": next((a for a in self.result.get("active", []) if a["sym"] == sym), None),
                    "signal": next((s for s in self.result.get("signals", []) if s["sym"] == sym), None)}

    def trades_csv(self) -> str:
        cols = ["sym", "name", "setup", "signal_date", "entry_date", "entry", "stop0", "tgt", "exit_date", "exit", "exit_code", "days", "ret_pct", "r",
                "mfe_pct", "mae_pct", "atr", "rsi", "why", "exit_why"]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for t in self.past():
            w.writerow({k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()})
        return buf.getvalue()
