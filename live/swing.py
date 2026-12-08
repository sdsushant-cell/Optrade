"""Swing scanner for the Nifty 200: daily-candle setups today, and the same rules replayed over the past.

Rules (long only, cash stocks; India does not allow overnight short positions in the cash market):
  Breakout  close above the highest high of the previous 55 sessions, on at least 1.5x the 20-day average volume,
            in an uptrend (close above the 200-day average, 50-day above 200-day), RSI below 80.
  Pullback  uptrend (close > SMA200, SMA50 > SMA200, EMA20 > SMA50); in the 3 sessions before, price dipped to
            within 1% of the 20-day EMA or RSI fell below 45; today it closes above the previous high and the EMA20,
            with RSI 45-70: the dip is being bought.
Trade plan: buy at the signal day's close; stop 2 x ATR(14) below; target 4 x ATR above (2R); once a close is 2 ATR in
profit the stop moves to entry; exit at the close after 20 sessions if neither is hit. Backtests run in vectorbt on every
stock at once (see strategy.py), for these two setups and for any saved custom strategy.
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

import strategy as st
from engine import IST

log = logging.getLogger("swing")

N200_URLS = ["https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv",
             "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv"]
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
      "Accept": "text/csv,*/*"}
YEARS = 3                  # history fetched; the first ~200 sessions only warm up the 200-day average
WARM = 200
START = 60                 # sessions of history before the first backtest trade, for the indicators to settle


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


def pd_index(b):
    import pandas as pd
    return pd.to_datetime([r[0] for r in b])


def col(frame, sym, idx):
    v = frame[sym].reindex(idx).tolist()
    return [None if x != x else round(x, 4) for x in v]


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
        self.panel: st.Panel | None = None
        self.run_lock = threading.Lock()          # one vectorbt run at a time (the panel's indicator cache is shared)
        self.saved_path = data / "strategies.json"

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

    # ---------- strategies ----------
    def saved(self) -> list[dict]:
        try:
            return json.loads(self.saved_path.read_text(encoding="utf-8")) if self.saved_path.exists() else []
        except ValueError:
            return []

    def strategies(self) -> list[dict]:
        return [st.validate(x) | {"builtin": True} for x in st.BUILTINS] + [x | {"builtin": False} for x in self.saved()]

    def save_strategy(self, spec: dict, text: str = "") -> dict:
        s = st.validate(spec)
        if s["name"].lower() in {b["name"].lower() for b in st.BUILTINS}:
            raise st.SpecError(f"{s['name']} is a built-in setup's name; choose another")
        s["text"] = text[:2000]
        s["saved"] = dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M")
        keep = [x for x in self.saved() if x["name"].lower() != s["name"].lower()]
        if len(keep) >= 12:
            raise st.SpecError("Up to 12 custom strategies can be saved; delete one first")
        self.saved_path.write_text(json.dumps(keep + [s], indent=1), encoding="utf-8")
        self.kick.set()                           # rescan with it
        return s

    def delete_strategy(self, name: str) -> bool:
        a = self.saved()
        keep = [x for x in a if x["name"] != name]
        self.saved_path.write_text(json.dumps(keep, indent=1), encoding="utf-8")
        self.kick.set()
        return len(keep) < len(a)

    def try_strategy(self, spec: dict) -> dict:
        """Backtest one spec on the loaded history without saving it."""
        s = st.validate(spec)
        if not self.panel:
            raise st.SpecError("Daily candles are still loading; try again in a minute")
        names = {u["sym"]: u.get("name", u["sym"]) for u in self.universe}
        with self.run_lock:
            t0 = time.time()
            r = st.run(self.panel, s, start=self.panel.index[min(START, len(self.panel.index) - 1)])
            secs = time.time() - t0
        for t in r["trades"] + r["active"] + r["signals"]:
            t["name"] = names.get(t["sym"], t["sym"])
        r["trades"].sort(key=lambda t: t["exit_date"], reverse=True)
        per = {}
        for t in r["trades"]:
            per.setdefault(t["sym"], []).append(t)
        best = sorted(((k, st.stats(v)) for k, v in per.items() if len(v) >= 3), key=lambda kv: kv[1]["avg_ret"], reverse=True)
        return {"spec": s, "description": st.describe(s), "stats": st.stats(r["trades"]), "signals": r["signals"], "active": r["active"],
                "trades": r["trades"][:3000], "ntrades": len(r["trades"]), "seconds": round(secs, 2), "stocks": len(self.panel.columns),
                "best": [{"sym": k, **v} for k, v in best[:10]], "worst": [{"sym": k, **v} for k, v in best[-10:][::-1]]}

    def _compute(self, now: dt.datetime):
        names = {u["sym"]: u.get("name", u["sym"]) for u in self.universe}
        self._set(f"Backtesting {len(self.bars)} stocks with vectorbt")
        panel = st.Panel(self.bars)
        start = panel.index[min(START, len(panel.index) - 1)]
        trades, active, signals, setups, errors = [], [], [], {}, []
        strats = self.strategies()
        t0 = time.time()
        with self.run_lock:
            self.panel = panel
            for s in strats:
                try:
                    r = st.run(panel, s, start=start)
                except Exception as e:                     # a bad saved strategy must not stop the scan
                    log.exception("strategy %s", s["name"])
                    errors.append(f"{s['name']}: {e}")
                    continue
                for t in r["signals"] + r["active"]:
                    t["builtin"] = s["builtin"]
                trades += r["trades"]
                active += r["active"]
                signals += r["signals"]
                setups[s["name"]] = st.stats(r["trades"]) | {"builtin": s["builtin"], "description": st.describe(s), "summary": s.get("summary", "")}
            secs = time.time() - t0
            charts = {}
            ema20, sma50, sma200 = (panel.ind(st.E("ema", 20)), panel.ind(st.E("sma", 50)), panel.ind(st.E("sma", 200)))
        for sym, b in self.bars.items():
            k = max(0, len(b) - 260)
            idx = pd_index(b[k:])
            charts[sym] = {"sym": sym, "name": names.get(sym, sym), "bars": b[k:],
                           "sma50": col(sma50, sym, idx), "sma200": col(sma200, sym, idx), "ema20": col(ema20, sym, idx)}
        for t in trades + active + signals:
            t["name"] = names.get(t["sym"], t["sym"])
        by_stock: dict[tuple, list] = {}
        for t in trades:
            by_stock.setdefault((t["sym"], t["setup"]), []).append(t)
        for x in signals + active:
            x["hist"] = st.stats(by_stock.get((x["sym"], x["setup"]), []))
        signals.sort(key=lambda x: ((x["hist"].get("avg_ret") or -99) if x["hist"].get("n", 0) >= 3 else -50), reverse=True)
        active.sort(key=lambda a: a["entry_date"], reverse=True)
        trades.sort(key=lambda t: t["exit_date"], reverse=True)
        setups["All"] = st.stats(trades)
        last = max((b[-1][0] for b in self.bars.values()), default="")
        live = now.weekday() < 5 and last == now.date().isoformat() and now.hour * 60 + now.minute < 15 * 60 + 30
        self.status = f"Scanned {len(self.bars)} stocks at {now:%H:%M} ({len(strats)} strategies in {secs:.1f}s)" + (f"; failed: {'; '.join(errors)}" if errors else "")
        with self.lock:
            self.trades, self.charts = trades, charts
            self.result = {"status": self.status, "universe": self.src, "scanned": len(self.bars), "asof": last, "provisional": live,
                           "updated": now.strftime("%Y-%m-%d %H:%M"), "from": start.strftime("%Y-%m-%d"), "signals": signals, "active": active,
                           "setups": setups, "ntrades": len(trades), "engine": f"vectorbt, {secs:.1f}s for {len(strats)} strategies",
                           "saved": [{"name": x["name"], "summary": x.get("summary", ""), "text": x.get("text", ""), "description": st.describe(x)} for x in self.saved()]}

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
