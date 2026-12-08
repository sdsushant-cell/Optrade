"""NSE stock intraday scalper: paper trading on live Upstox prices.

The US scalper's engine (usengine.USEngine) with an Indian market profile: 09:15-15:30 IST, last entry 15:00,
square-off 15:15, ₹0.05 ticks, intraday (MIS) charges, long and short. The universe is re-ranked every morning
from the swing scanner's Nifty 200 daily history: of the 150 stocks with the most 20-day turnover, the 100 with
the highest 60-session beta to the Nifty 50. Prices, bid/ask and the exchange VWAP come from the Upstox feed
the options scalper already holds open. No orders are ever sent to the broker.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import quote

from engine import IST
from usengine import Market, USEngine, USPortfolio

log = logging.getLogger("in")
NIFTY = "NSE_INDEX|Nifty 50"
DEFAULTS = {"budget": 50000, "sl": 0.5, "tgt": 1.0, "trig": 0.5, "gap": 0.3, "tbars": 15, "maxt": 40, "maxopen": 5,
            "dll": 5000, "maxspread": 0.10, "vwapf": True, "rsif": True, "shorts": True}


def charges(entry: float, exit_: float, qty: int, side: str) -> float:
    """Estimated intraday equity charges, both legs: brokerage 0.03% or ₹20 an order (lower), STT 0.025% on the sell,
    NSE transaction 0.00297%, SEBI ₹10 a crore, stamp duty 0.003% on the buy, 18% GST on brokerage + exchange + SEBI."""
    buy, sell = (entry, exit_) if side == "long" else (exit_, entry)
    b, s = buy * qty, sell * qty
    brok = min(20, b * 0.0003) + min(20, s * 0.0003)
    exch = (b + s) * 0.0000297
    sebi = (b + s) * 1e-6
    return brok + s * 0.00025 + exch + sebi + b * 0.00003 + 0.18 * (brok + exch + sebi)


NSE = Market("in", IST, 555, 375, 345, 360, 0.05, "₹", "en-IN", charges, DEFAULTS, "charges", "NSE")


def market_state(now: dt.datetime | None = None) -> str:
    now = (now or dt.datetime.now(IST)).astimezone(IST)
    if now.weekday() >= 5:
        return "closed"
    m = NSE.minute(now)
    return "open" if 0 <= m < 375 else "pre" if -135 <= m < 0 else "closed"


def _beta(rows: list[list], idx: dict, n: int = 60) -> float | None:
    pts = [(r[0], r[4]) for r in rows if r[0] in idx]
    rs, rm = [], []
    for (d0, c0), (d1, c1) in zip(pts, pts[1:]):
        if c0 and idx[d0]:
            rs.append(c1 / c0 - 1)
            rm.append(idx[d1] / idx[d0] - 1)
    rs, rm = rs[-n:], rm[-n:]
    if len(rs) < 30:
        return None
    ms, mm = sum(rs) / len(rs), sum(rm) / len(rm)
    var = sum((b - mm) ** 2 for b in rm)
    return sum((a - ms) * (b - mm) for a, b in zip(rs, rm)) / var if var else None


def _minute_rows(raw: list[list]) -> list[dict]:
    """Upstox candles [ts, o, h, l, c, v, oi] (any order) -> regular-session bars {d, m, o, h, l, c, v}, oldest first."""
    out = []
    for ts, o, h, l, c, v, *_ in raw:
        t = dt.datetime.fromisoformat(ts).astimezone(IST)
        m = NSE.minute(t)
        if 0 <= m < 375:
            out.append({"d": t.date(), "m": m, "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v or 0)})
    out.sort(key=lambda b: (b["d"], b["m"]))
    return out


class INApp:
    """Ranks, warms up and runs the NSE stock scalper; rebuilt on every daily Upstox login."""

    def __init__(self, data: Path, scan, n: int = 100):
        self.data, self.scan, self.n = data, scan, n
        self.logdir = data / "logs-in"
        self.settings_path = data / "settings_in.json"
        self.pf: USPortfolio | None = None
        self.keys: dict[str, USEngine] = {}
        self.status = "Waiting for the Upstox login"
        self.basis = ""
        self.gen = 0
        self.hb = None

    def set_status(self, s):
        self.status = s
        if self.pf:
            self.pf.status = s
        log.info("NSE: %s", s)

    def start(self, rest, feed, fallback):
        """Called from the options scalper's daily start, with its REST client and live feed."""
        self.gen += 1
        threading.Thread(target=self._boot, args=(rest, feed, fallback, self.gen), daemon=True, name="in-boot").start()
        if not self.hb:
            self.hb = threading.Thread(target=self._heartbeat, daemon=True, name="in-heartbeat")
            self.hb.start()

    # ---------- universe ----------
    def _rank(self, rest, fallback) -> list[dict]:
        today = dt.datetime.now(IST).date()
        for i in range(600):                         # the swing scanner loads the Nifty 200 history; wait up to 10 min
            if self.scan.hist_date == today and self.scan.bars:
                break
            if i % 15 == 0:
                self.set_status(f"Waiting for the Nifty 200 daily history from the swing scanner ({self.scan.status})")
            time.sleep(1)
        bars, uni = self.scan.bars, {u["sym"]: u for u in self.scan.universe}
        if not bars:
            rows = fallback()[:self.n]
            self.basis = f"the {len(rows)} most liquid F&O stocks (no daily history for beta)"
            return [{**r, "beta": None, "dollar_vol": None, "range_pct": None} for r in rows]
        to, frm = today.isoformat(), (today - dt.timedelta(days=200)).isoformat()
        idx = {}
        try:
            j = rest.get(f"/v3/historical-candle/{quote(NIFTY, safe='')}/days/1/{to}/{frm}")
            idx = {ts[:10]: float(c) for ts, o, h, l, c, *_ in j.get("data", {}).get("candles", [])}
        except Exception as e:
            log.warning("Nifty 50 daily: %s", e)
        rows = []
        for sym, b in bars.items():
            if sym not in uni or len(b) < 25:
                continue
            last = [r for r in b if r[0] < to][-20:]
            if not last:
                continue
            turnover = sum(r[4] * r[5] for r in last) / len(last)
            rng = sum((r[2] - r[3]) / r[4] for r in last if r[4]) / len(last) * 100
            rows.append({"sym": sym, "name": uni[sym].get("name", sym), "key": uni[sym]["key"], "beta": _beta(b, idx) if idx else None,
                         "dollar_vol": turnover, "range_pct": round(rng, 2)})
        liquid = sorted(rows, key=lambda r: -r["dollar_vol"])[:max(self.n, int(self.n * 1.5))]
        if idx:
            pick = sorted(liquid, key=lambda r: -(r["beta"] if r["beta"] is not None else -9))[:self.n]
            self.basis = (f"the {len(pick)} highest-beta (to the Nifty 50, 60 sessions) of the {len(liquid)} Nifty 200 stocks "
                          "with the most 20-day turnover")
        else:
            pick = liquid[:self.n]
            self.basis = f"the {len(pick)} Nifty 200 stocks with the most 20-day turnover (Nifty 50 history unavailable, no beta)"
        for r in pick:
            if r["beta"] is not None:
                r["beta"] = round(r["beta"], 2)
        return sorted(pick, key=lambda r: -r["dollar_vol"])

    # ---------- boot ----------
    def _boot(self, rest, feed, fallback, gen):
        try:
            self.pf, self.keys = None, {}
            rows = self._rank(rest, fallback)
            if gen != self.gen:
                return
            settings = {}
            try:
                settings = json.loads(self.settings_path.read_text())
            except (OSError, ValueError):
                pass
            pf = USPortfolio(self.logdir, settings, NSE)
            today = dt.datetime.now(IST).date()
            to, frm = (today - dt.timedelta(days=1)).isoformat(), (today - dt.timedelta(days=8)).isoformat()
            keys = {}
            for i, r in enumerate(rows):
                self.set_status(f"Loading 1-minute candles ({i + 1}/{len(rows)}: {r['sym']})")
                e = USEngine(pf, r)
                bars = []
                try:                                  # the last earlier session seeds EMA/RSI; today's minutes so far
                    j = rest.get(f"/v3/historical-candle/{quote(r['key'], safe='')}/minutes/1/{to}/{frm}")
                    prev = _minute_rows(j.get("data", {}).get("candles", []))
                    if prev:
                        last = prev[-1]["d"]
                        bars = [b for b in prev if b["d"] == last]
                    time.sleep(0.12)
                    bars += _minute_rows(rest.intraday(r["key"]))
                except Exception as ex:
                    log.warning("NSE history %s: %s", r["sym"], ex)
                prev_close = next((b["c"] for b in reversed(bars) if b["d"] < today), None)
                e.warmup(bars, {"chartPreviousClose": prev_close})
                pf.engines[r["sym"]] = e
                keys[r["key"]] = e
                time.sleep(0.12)
            if gen != self.gen:
                return
            pf.note("ALL", f"Paper trading {len(rows)} NSE stocks intraday: {self.basis}. Rules: on a bullish EMA 9/21 cross go long, on a bearish one "
                           "go short (intraday, squared off the same day), only when price agrees with the exchange VWAP and RSI shows momentum. "
                           "Prices from the Upstox feed; fills at the live bid/ask, otherwise last price ± 2 bps. Charges are estimated for an "
                           "intraday (MIS) order. No order is sent to the broker.")
            self.keys, self.pf = keys, pf
            feed.subscribe(list(keys), "full")
            self.set_status("Live: Upstox feed" if market_state() == "open" else "Ready. NSE closed, waiting for 09:15 IST")
        except Exception as e:
            log.exception("NSE boot")
            self.set_status(f"Error: {e}")

    # ---------- live ----------
    def on_feed(self, key: str, f: dict, q: dict):
        """From the options scalper's feed handler: q is upstox.parse(f)."""
        e = self.keys.get(key)
        pf = self.pf
        if not e or not pf or not q.get("ltp"):
            return
        node = (f.get("fullFeed") or {}).get("marketFF") or {}
        ltpc = node.get("ltpc") or {}
        try:
            vtt = int(node.get("vtt") or 0)
        except (TypeError, ValueError):
            vtt = 0
        with pf.lock:
            e.on_quote({"price": q["ltp"], "bid": q.get("bid"), "ask": q.get("ask"), "vwap": q.get("atp"), "day_volume": vtt or None,
                        "prev_close": ltpc.get("cp")}, dt.datetime.now(IST))

    def _heartbeat(self):
        while True:
            time.sleep(1)
            pf = self.pf
            if not pf:
                continue
            try:
                pf.heartbeat()
                if market_state() == "open" and not pf.status.startswith("Live") and any(e.last_tick for e in pf.engines.values()):
                    self.set_status("Live: Upstox feed")
            except Exception:
                log.exception("NSE heartbeat")

    def state(self, sel: str = "") -> dict:
        now = dt.datetime.now(IST)
        ms = market_state(now)
        base = {"live": True, "clock": NSE.hms(now), "market": ms, "marketOpen": ms == "open", "nextIn": 60 - now.second, "mode": "stream", "ist": now.strftime("%H:%M")}
        pf = self.pf
        if not pf:
            return {**base, "status": self.status, "booting": True, "candles": [], "trades": [], "log": [], "settings": {}, "instruments": []}
        with pf.lock:
            e = pf.engines.get(sel or "") or next(iter(pf.engines.values()), None)
            s = {**base, "status": pf.status, "trades": pf.trades, "log": pf.log[:200], "halt": pf.halt, "run": pf.run, "ended": pf.ended,
                 "settings": pf.settings_blob(), "openCount": pf.open_count(), "instruments": [x.summary(now) for x in pf.engines.values()]}
            if e:
                s.update(e.detail(now))
            return s

    def save_settings(self, body: dict) -> dict:
        if not self.pf:
            raise RuntimeError("not ready")
        P = self.pf.update_settings(body)
        self.settings_path.write_text(json.dumps(P, indent=1))
        return P
