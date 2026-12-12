"""Swing scanner for the Nifty 500: daily-candle setups today, and the same rules replayed over the past.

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
import store
import datetime as dt
import io
import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

import momentum as mom
import strategy as st
from engine import IST

log = logging.getLogger("swing")

N200_URLS = ["https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv",
             "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv"]
N500_URLS = ["https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
             "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"]
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
      "Accept": "text/csv,*/*"}
YEARS = 5                  # history fetched; the first ~250 sessions only warm up the 200-day average and 52-week ranges
NIFTY = "NSE_INDEX|Nifty 50"
WARM = 200
START = 60                 # sessions of history before the first backtest trade, for the indicators to settle


# ---------- universe ----------
def nifty200(cache: Path) -> tuple[list[dict], str] | None:
    """[{sym, name, isin, industry}] from NSE's published Nifty 200 list, else the last saved copy."""
    return nifty_list(cache, N200_URLS, "Nifty 200", 150)


def nifty500(cache: Path) -> tuple[list[dict], str] | None:
    """The Nifty 500 list, else the last saved copy."""
    return nifty_list(cache, N500_URLS, "Nifty 500", 400)


def nifty_list(cache: Path, urls: list[str], label: str, least: int) -> tuple[list[dict], str] | None:
    for url in urls:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            rows = _parse_n200(r.text)
            if len(rows) >= least:
                cache.write_text(r.text, encoding="utf-8")
                return rows, f"NSE's {label} list ({len(rows)} stocks)"
        except Exception as e:
            log.warning("%s list from %s failed: %s", label, url, e)
    if cache.exists():
        rows = _parse_n200(cache.read_text(encoding="utf-8"))
        if rows:
            when = dt.datetime.fromtimestamp(cache.stat().st_mtime, IST).date().isoformat()
            return rows, f"{label} list saved on {when} ({len(rows)} stocks)"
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


def pd_series(b):
    if not b:
        return None
    import pandas as pd
    return pd.Series([r[4] for r in b], index=pd.to_datetime([r[0] for r in b])).sort_index()


def pd_ts(d: str):
    import pandas as pd
    return pd.Timestamp(d)


def col(frame, sym, idx):
    v = frame[sym].reindex(idx).tolist()
    return [None if x != x else round(x, 4) for x in v]


# ---------- scanner ----------
class Scanner:
    def __init__(self, data: Path, logdir: Path):
        self.data, self.logdir = data, logdir
        self.cache = data / "nifty500.csv"
        self.cache200 = data / "nifty200.csv"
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
        self.idx_bars: list[list] = []
        self.hist = None                          # datastore.Store: the price-history database, when the app provides one
        self.hist_ver = None                      # the history database's split-adjustment version the loaded candles follow
        self.panels: dict = {}                    # (timeframe, stocks, from, to) -> Panel, for builder backtests on other data
        self.db_note = ""
        self.book = mom.Book(data / "momentum.json")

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
                elif self.hist and self.hist_ver is not None and self.hist.version != self.hist_ver:
                    self._readjust(now)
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
        self._set("Loading the Nifty 500 list")
        got = nifty500(self.cache) or nifty200(self.cache200)
        if got:
            self.universe, self.src = got
        else:
            self.universe = self.fallback()
            self.src = f"the {len(self.universe)} most liquid F&O stocks (the Nifty 500 list could not be downloaded)"
        to, frm = now.date().isoformat(), (now.date() - dt.timedelta(days=365 * YEARS + 10)).isoformat()
        bars, asked, from_db = {}, 0, 0
        try:
            self.idx_bars, n = self._daily({"sym": "NIFTY", "name": "Nifty 50", "key": NIFTY}, frm, to, None)
            asked += n
        except Exception as e:
            log.warning("Nifty 50 daily candles failed: %s", e)
        last_session = self.idx_bars[-1][0] if self.idx_bars else None
        for i, u in enumerate(self.universe):
            self._set(f"Loading daily candles ({i + 1}/{len(self.universe)}: {u['sym']})")
            try:
                rows, n = self._daily(u, frm, to, last_session)
                asked += n
                from_db += n == 0
                if len(rows) > WARM + 10:
                    bars[u["sym"]] = rows
            except Exception as e:
                log.warning("daily candles for %s failed: %s", u["sym"], e)
        self.db_note = (f"{from_db} of {len(self.universe)} stocks read straight from the history database, "
                        f"{asked} Upstox requests for missing days" if self.hist else f"{asked} Upstox requests (no history database)")
        log.info("swing history: %s", self.db_note)
        self.bars = bars
        self.panels.clear()
        self.hist_ver = self.hist.version if self.hist else None
        self.hist_date = now.date()
        self.last_full = time.time()
        self._today_bars(now)
        self._compute(now)

    def _readjust(self, now: dt.datetime):
        """Split or bonus adjustments changed: re-read the loaded stocks from the database (no Upstox requests)."""
        ver = self.hist.version
        self._set("Applying split and bonus adjustments")
        for sym, b in list(self.bars.items()):
            rows = self.hist.rows("nse", "day", sym, since=b[0][0], adjust=True)
            if rows:
                if b[-1][0] > rows[-1][0]:
                    rows.append(b[-1])                   # today's provisional candle (already in today's terms)
                self.bars[sym] = rows
        self.panels.clear()
        self.hist_ver = ver
        self._compute(now)

    def _daily(self, u: dict, frm: str, to: str, last_session: str | None) -> tuple[list[list], int]:
        """Daily candles from frm: from the history database, topped up from Upstox only for the days it lacks (and saved
        back, so the next login needs no request). Returns (rows, Upstox requests made)."""
        import datastore
        adj = u["sym"] != "NIFTY"
        have = self.hist.rows("nse", "day", u["sym"], since=frm, adjust=adj) if self.hist else []
        if have and last_session and have[-1][0] >= last_session:
            return have, 0
        start = have[-1][0] if have else frm
        j = self.rest.get(f"/v3/historical-candle/{quote(u['key'], safe='')}/days/1/{to}/{start}")
        time.sleep(0.25)
        new = [[ts[:10], float(o), float(h), float(l), float(c), float(v or 0)] for ts, o, h, l, c, v, *_ in j.get("data", {}).get("candles", [])]
        new = datastore.complete("nse", new)
        if self.hist and new:
            self.hist.put("nse", "day", u["sym"], new, name=u.get("name"), key=u.get("key"))
            return self.hist.rows("nse", "day", u["sym"], since=frm, adjust=adj), 1
        d = {r[0]: r for r in have}
        d.update({r[0]: r for r in datastore.clean(new)})
        return [d[k] for k in sorted(d)], 1

    def _today_bars(self, now: dt.datetime):
        """Today's open/high/low/last from one batch quote call, as a provisional daily candle."""
        if now.weekday() >= 5 or now.hour * 60 + now.minute < 9 * 60 + 15:
            return
        keys = {u["key"]: u["sym"] for u in self.universe if u["sym"] in self.bars}
        if self.idx_bars:
            keys[NIFTY] = "^NIFTY"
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
                b = self.idx_bars if sym == "^NIFTY" else self.bars[sym]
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
        if s.get("rotate") or s.get("bars"):
            raise st.SpecError("Rotation and weekly/monthly strategies can be backtested but not added to the daily scan; "
                               "the backtest is kept in Backtest history")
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

    TF = {"day": ("Daily", 450, None), "60m": ("1 hour", 60, 730), "15m": ("15 minutes", 21, 182),
          "week": ("Weekly", 2200, None), "month": ("Monthly", 6000, None)}   # label, warm-up days, default span
    MAX_CELLS = 4_000_000                           # stocks x candles held at once (memory)

    def basket(self, opts: dict) -> list[str]:
        """The stocks to test: a typed list, an industry of the Nifty 500, or (empty) all of them."""
        raw = str(opts.get("stocks") or "").upper()
        if raw.strip():
            syms = [x for x in (t.strip() for t in raw.replace(";", ",").replace("\n", ",").replace(" ", ",").split(",")) if x]
            return list(dict.fromkeys(syms))[:500]
        ind = str(opts.get("industry") or "")
        if ind:
            return [u["sym"] for u in self.universe if u.get("industry") == ind]
        return []

    def _panel_for(self, opts: dict):
        """(panel, start, label) for a builder backtest: the scan's own daily panel, or one built from the history database
        for another timeframe, a basket of stocks or a date range (with a warm-up before the start for the indicators)."""
        tf = opts.get("tf") or "day"
        if tf not in self.TF:
            raise st.SpecError("timeframe must be day, week, month, 60m or 15m")
        stocks, frm, to = self.basket(opts), str(opts.get("from") or "")[:10], str(opts.get("to") or "")[:10]
        if tf == "day" and not stocks and not frm and not to:
            if not self.panel:
                raise st.SpecError("Daily candles are still loading; try again in a minute")
            return self.panel, self.panel.index[min(START, len(self.panel.index) - 1)], "all Nifty 500 stocks, daily"
        if tf in ("60m", "15m") and not self.hist:
            raise st.SpecError("The history database is not available")
        label, warm, span = self.TF[tf]
        today = dt.date.today()
        if not frm:
            frm = (today - dt.timedelta(days=span)).isoformat() if span else ""
        key = (tf, tuple(stocks), frm, to)
        if key in self.panels:
            return self.panels[key]
        syms = stocks or [u["sym"] for u in self.universe]
        since = (dt.date.fromisoformat(frm) - dt.timedelta(days=warm)).isoformat() if frm else None
        bars, cells, missing = {}, 0, []
        for sym in syms:
            if tf in ("week", "month"):
                rows = (self.hist.rows("nse", "day", sym, since=since, until=to or None, adjust=True) if self.hist else []) \
                    or [r for r in self.bars.get(sym, []) if (not since or r[0] >= since) and (not to or r[0] <= to)]
                rows = st.resample(rows, tf)
                if len(rows) >= 30:
                    bars[sym] = rows
                    cells += len(rows)
                else:
                    missing.append(sym)
                continue
            if tf == "day" and sym in self.bars and not (self.hist and since and self.bars[sym][0][0] > since):
                rows = [r for r in self.bars[sym] if (not since or r[0] >= since) and (not to or r[0] <= to)]
            else:
                rows = self.hist.rows("nse", tf, sym, since=since, until=(to + " 23:59" if to and tf != "day" else to or None), adjust=True) if self.hist else []
            if len(rows) < 60:
                missing.append(sym)
                continue
            bars[sym] = rows
            cells += len(rows)
            if cells > self.MAX_CELLS:
                raise st.SpecError(f"That is too much {label.lower()} data at once (over {self.MAX_CELLS:,} candles); "
                                   "pick a shorter date range or fewer stocks")
        if not bars:
            raise st.SpecError(f"No {label.lower()} candles for these stocks in that range yet"
                               + (" (the history download may still be filling it in; see the Data page)" if tf != "day" else ""))
        panel = st.Panel(bars)
        start = pd_ts(frm) if frm else panel.index[min({"week": 30, "month": 12}.get(tf, START), len(panel.index) - 1)]
        desc = (f"{len(bars)} stock{'s' if len(bars) > 1 else ''}" + (f" ({', '.join(list(bars)[:6])}{'…' if len(bars) > 6 else ''})" if stocks else "")
                + f", {label.lower()}" + (f", {frm or 'start'} to {to or 'latest'}") + (f"; no data for {', '.join(missing[:8])}" if missing else ""))
        out = (panel, start, desc)
        if len(self.panels) >= 2:
            self.panels.pop(next(iter(self.panels)))
        self.panels[key] = out
        return out

    def try_strategy(self, spec: dict, opts: dict | None = None) -> dict:
        """Backtest one spec without saving it: on the scan's daily panel, or on another timeframe, basket or date range."""
        s = st.validate(spec)
        opts = dict(opts or {})
        if s.get("bars") and (opts.get("tf") or "day") == "day":
            opts["tf"] = s["bars"]                     # "20 week SMA ... every week" runs on weekly candles
        names = {u["sym"]: u.get("name", u["sym"]) for u in self.universe}
        with self.run_lock:
            panel, start, desc = self._panel_for(opts)
            t0 = time.time()
            r = st.rotate_run(panel, s, start=start, bench=self._bench()) if s.get("rotate") else st.run(panel, s, start=start)
            secs = time.time() - t0
        for t in r["trades"] + r["active"] + r["signals"]:
            t["name"] = names.get(t["sym"], t["sym"])
        r["trades"].sort(key=lambda t: t["exit_date"], reverse=True)
        per = {}
        for t in r["trades"]:
            per.setdefault(t["sym"], []).append(t)
        best = sorted(((k, st.stats(v)) for k, v in per.items() if len(v) >= 3), key=lambda kv: kv[1]["avg_ret"], reverse=True)
        tf = opts.get("tf") or "day"
        if not s.get("rotate"):
            try:
                with self.run_lock:
                    r["portfolio"] = st.portfolio(panel, r["trades"], r["active"], start=start, bench=self._bench())
                r["portfolio"]["note"] = ("All trades run as one account: money split into 10 equal slots, a signal taken only while a slot is free "
                                          "(the rest skipped), each position valued at the close, costs included. ")
            except Exception:
                log.exception("portfolio curve")
        port = r.get("portfolio")
        if port and port.get("every"):
            port["note"] = ("Equal money in each pick, 0.25% round-trip cost per stock bought and sold, empty slots held in cash. "
                            "Tested on today's Nifty 500 members, so stocks that left the index in the past are missing "
                            "(this flatters old results a little).")
            for b in port["rebalances"]:
                b["names"] = [names.get(x, x) for x in b["picks"]]
        if port:
            port["note"] = (port.get("note") or "") + ("Tested on today's Nifty 500 members, so stocks that left the index in the past are missing "
                                                       "(this flatters old results a little)." if "today's Nifty 500" not in (port.get("note") or "") else "")
        return {"spec": s, "portfolio": port, "description": st.describe(s), "stats": st.stats(r["trades"]), "signals": r["signals"], "active": r["active"],
                "trades": r["trades"][:3000], "ntrades": len(r["trades"]), "seconds": round(secs, 2), "stocks": len(panel.columns),
                "tested_on": desc, "tf": tf, "unit": {"day": "sessions", "week": "weeks", "month": "months"}.get(tf, "candles"),
                "best": [{"sym": k, **v} for k, v in best[:10]], "worst": [{"sym": k, **v} for k, v in best[-10:][::-1]]}

    def _bench(self):
        """Nifty 50 daily closes for the rotation's benchmark line (longest history the database has)."""
        b = []
        if self.hist:
            try:
                b = self.hist.rows("nse", "day", "NIFTY")
            except Exception:
                b = []
        return pd_series(b if len(b) > len(self.idx_bars) else self.idx_bars)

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
        momentum = self._momentum(panel, now)
        last = max((b[-1][0] for b in self.bars.values()), default="")
        live = now.weekday() < 5 and last == now.date().isoformat() and now.hour * 60 + now.minute < 15 * 60 + 30
        self.status = f"Scanned {len(self.bars)} stocks at {now:%H:%M} ({len(strats)} strategies in {secs:.1f}s)" + (f"; failed: {'; '.join(errors)}" if errors else "")
        with self.lock:
            self.trades, self.charts = trades, charts
            self.result = {"status": self.status, "universe": self.src, "scanned": len(self.bars), "asof": last, "provisional": live,
                           "updated": now.strftime("%Y-%m-%d %H:%M"), "from": start.strftime("%Y-%m-%d"), "signals": signals, "active": active,
                           "setups": setups, "ntrades": len(trades), "engine": f"vectorbt, {secs:.1f}s for {len(strats)} strategies", "momentum": momentum,
                           "db": self.db_note, "industries": sorted({u.get("industry") for u in self.universe if u.get("industry")}),
                           "saved": [{"name": x["name"], "summary": x.get("summary", ""), "text": x.get("text", ""), "description": st.describe(x)} for x in self.saved()]}

    def _momentum(self, panel: st.Panel, now: dt.datetime) -> dict:
        """12-1 momentum: backtest on the loaded history, today's ranking, and the forward paper book (trades after a full session)."""
        try:
            close = panel.f["close"]
            idx = pd_series(self.idx_bars)
            reg = mom.regime(idx, close.index)
            last = len(close) - 1
            asof = close.index[last].strftime("%Y-%m-%d")
            prices = {k: float(v) for k, v in close.ffill().iloc[last].items() if v == v}
            names = {u["sym"]: u.get("name", u["sym"]) for u in self.universe}
            rank = mom.ranking(close, last)
            risk_on = bool(reg.iloc[last])
            live = now.weekday() < 5 and asof == now.date().isoformat() and now.hour * 60 + now.minute < 15 * 60 + 30
            if self.hist and self.book.s:
                self.book.splits({k: self.hist.applied("nse", k, shares=True) for k in self.book.s.get("hold", {})})
            if asof == now.date().isoformat() and not live and self.book.due(asof) and len(close) > 260:
                self.book.rebalance(asof, prices, [s for s, _ in rank], risk_on,
                                    f"Top {mom.TOP} by 12-1 momentum" if risk_on else "Nifty 50 below its 200-day average: all cash")
            elif self.book.s and not live:
                self.book.mark(asof, prices)
                self.book.save()
            view = self.book.view(prices)
            for r in view.get("holdings", []):
                r["name"] = names.get(r["sym"], r["sym"])
            ix = idx.dropna() if idx is not None else None
            return {"rule": mom.RULE, "asof": asof, "risk_on": risk_on, "provisional": live,
                    "index": {"close": float(ix.iloc[-1]), "sma200": float(ix.rolling(200).mean().iloc[-1])} if ix is not None and len(ix) >= 200 else None,
                    "ranking": [{"sym": s, "name": names.get(s, s), "mom_pct": v * 100, "last": prices.get(s)} for s, v in rank],
                    "backtest": mom.backtest(close, idx), "book": view, "top": mom.TOP, "cost_pct": mom.COST_PCT}
        except Exception as e:
            log.exception("momentum")
            return {"error": str(e)}

    def _save_signals(self, now: dt.datetime):
        """After the close, keep the day's final setups and open trades in the log database, once per day."""
        r = self.result
        if not r.get("signals") and not r.get("active") or r.get("provisional") or r.get("asof") != now.date().isoformat() or self.saved_for == now.date():
            return
        store.get(self.data / "optrade.db").put_swing(now.date().isoformat(), r["signals"], r.get("active", []))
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
            full = self.bars.get(sym) or c["bars"]         # whole history: the page zooms; indicators are drawn there
            first = full[0][0]
            acts = []
            if self.hist:
                try:
                    acts = [a for a in self.hist.actions("nse", sym) if a["date"] >= first]
                except Exception:
                    acts = []
            return {"sym": c["sym"], "name": c["name"], "bars": full, "actions": acts, "trades": [t for t in self.trades if t["sym"] == sym and t["exit_date"] >= first],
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
