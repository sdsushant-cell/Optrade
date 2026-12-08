"""Scalping strategy and paper broker driven by live ticks, across many underlyings.

Each underlying (Nifty, Bank Nifty, Sensex, liquid F&O stocks) runs the same rules:
buy the ATM CE on a bullish EMA 9/21 cross, the ATM PE on a bearish one, only when
price agrees with VWAP and RSI shows momentum. A shared Portfolio holds the settings,
the risk limits, the trade blotter and the decision log. Stops, targets and the trail
are percentages of the option premium so they mean the same thing on a ₹15 stock
option and a ₹300 index option. No orders are ever sent to the broker.
"""
from __future__ import annotations

import bisect
import csv
import datetime as dt
import json
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DAY_MIN = 375          # 09:15 to 15:30
LAST_ENTRY = 345       # 15:00
SQUARE_OFF = 360       # 15:15
STALE_S = 10           # an option quote older than this is not traded on

DEFAULTS = {"budget": 25000, "sl": 10.0, "tgt": 16.0, "trig": 8.0, "gap": 5.0, "tbars": 8, "maxt": 30, "maxopen": 3,
            "dll": 15000, "maxspread": 2.0, "vwapf": True, "rsif": True}
SETTINGS_VERSION = 2   # v1 used points and lots for Nifty only


def minute_of(t: dt.datetime) -> int:
    return t.hour * 60 + t.minute - (9 * 60 + 15)


def hms(t: dt.datetime) -> str:
    return t.strftime("%H:%M:%S")


def inr(x: float) -> str:
    return ("−" if x < 0 else "") + "₹" + f"{abs(round(x)):,}"


def sgn(x: float) -> str:
    return ("+" if x > 0 else "−" if x < 0 else "") + f"{abs(x):.2f}"


def r05(x: float) -> float:
    return max(0.05, round(x * 20) / 20)


def charges(entry: float, exit_: float, qty: int, bse: bool) -> float:
    """Estimated round-trip charges for buying and selling an option."""
    b, s = entry * qty, exit_ * qty
    ex = (0.000325 if bse else 0.0003503) * (b + s)
    sebi = (b + s) * 1e-6
    return 40 + 0.001 * s + ex + sebi + 0.00003 * b + 0.18 * (40 + ex + sebi)


class Portfolio:
    """Settings, limits and logs shared by every underlying."""

    def __init__(self, logdir: Path, settings: dict):
        self.lock = threading.RLock()
        if settings.get("v") != SETTINGS_VERSION:
            settings = {}
        self.P = {**DEFAULTS, **{k: v for k, v in settings.items() if k in DEFAULTS}}
        self.disabled: set[str] = set(settings.get("disabled", []))
        self.date = dt.datetime.now(IST).date()
        self.dir = logdir / self.date.isoformat()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.engines: dict[str, Engine] = {}
        self.trades: list[dict] = []
        self.log: list[dict] = []
        self.halt = False
        self.run = True
        self.ended = False
        self.status = "Starting"

    def settings_blob(self) -> dict:
        return {**self.P, "v": SETTINGS_VERSION, "disabled": sorted(self.disabled)}

    def note(self, sym: str, msg: str, kind: str = "info", bold: str = "", now: dt.datetime | None = None):
        now = now or dt.datetime.now(IST)
        e = {"t": hms(now), "s": sym, "b": bold, "m": msg, "c": kind}
        self.log.insert(0, e)
        del self.log[1500:]
        with open(self.dir / "decisions.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"date": self.date.isoformat(), **e}, ensure_ascii=False) + "\n")

    def open_count(self) -> int:
        return sum(1 for e in self.engines.values() if e.pos)

    def gate(self, sym: str) -> str | None:
        """Portfolio-level reason not to open a new position, or None."""
        P = self.P
        if not self.run:
            return "paused from the dashboard"
        if sym in self.disabled:
            return "trading is switched off for this instrument"
        if self.halt:
            return f"daily loss limit of {inr(P['dll'])} already hit"
        if len(self.trades) >= P["maxt"]:
            return f"the {P['maxt']}-trade daily cap is reached"
        if self.open_count() >= P["maxopen"]:
            return f"already holding the maximum of {P['maxopen']} open position{'s' if P['maxopen'] != 1 else ''}"
        return None

    def record(self, t: dict, now):
        t["n"] = len(self.trades) + 1
        self.trades.append(t)
        path = self.dir / "trades.csv"
        new = not path.exists()
        cols = ["n", "sym", "tin", "tout", "k", "type", "expiry", "key", "lots", "qty", "entry", "exit", "pts", "chg", "net", "why", "out"]
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: (round(v, 2) if isinstance(v, float) else v) for k, v in t.items()})
        day = sum(x["net"] for x in self.trades)
        if not self.halt and day <= -self.P["dll"]:
            self.halt = True
            self.note("ALL", f"Daily loss limit hit at {inr(day)}. No new entries on any instrument for the rest of the session.", "loss", now=now)

    def heartbeat(self):
        now = dt.datetime.now(IST)
        with self.lock:
            for e in self.engines.values():
                e.heartbeat(now)
            if minute_of(now) >= DAY_MIN and not self.ended and any(e.candles for e in self.engines.values()):
                self.ended = True
                net = sum(x["net"] for x in self.trades)
                self.note("ALL", f"Session closed. {len(self.trades)} trades across {len({t['sym'] for t in self.trades})} instruments, net {inr(net)}. Logs are in {self.dir}.", now=now)

    def set_run(self, run: bool):
        with self.lock:
            self.run = run
            self.note("ALL", "Resumed: new entries allowed." if run else "Paused from the dashboard: no new entries; open positions are still managed.")

    def update_settings(self, s: dict) -> dict:
        with self.lock:
            for k, v in s.items():
                if k in DEFAULTS:
                    d = DEFAULTS[k]
                    self.P[k] = bool(v) if isinstance(d, bool) else type(d)(v)
            if "disabled" in s:
                was = self.disabled
                self.disabled = {x for x in s["disabled"] if x in self.engines}
                if set(s) == {"disabled"}:
                    on, off = sorted(was - self.disabled), sorted(self.disabled - was)
                    self.note("ALL", "; ".join(([f"Trading turned off for {', '.join(off)}"] if off else []) + ([f"Trading turned back on for {', '.join(on)}"] if on else []))
                              + (". Open positions are still managed to their exit." if off else ".") if on or off else "Trading list unchanged.")
                    return self.settings_blob()
            P = self.P
            self.note("ALL", f"Settings changed: budget {inr(P['budget'])} a trade, stop {P['sl']}%, target {P['tgt']}%, trail at +{P['trig']}% with a {P['gap']}% gap, "
                             f"time stop {P['tbars']} min, max {P['maxopen']} open, cap {P['maxt']} trades, loss limit {inr(P['dll'])}, max spread {P['maxspread']}%, "
                             f"VWAP filter {'on' if P['vwapf'] else 'off'}, RSI filter {'on' if P['rsif'] else 'off'}"
                             + (f", trading off for {', '.join(sorted(self.disabled))}" if self.disabled else "") + ".")
            return self.settings_blob()


class Engine:
    """One underlying: candles, indicators, option quotes and at most one position."""

    def __init__(self, pf: Portfolio, sym: str, name: str, kind: str, lot: int, expiry: str, chain: dict, bse: bool = False):
        self.pf, self.sym, self.name, self.kind = pf, sym, name, kind
        self.lot, self.expiry, self.chain, self.bse = lot, expiry, chain, bse
        self.strikes = sorted({k for k, _ in chain})
        self.keys = set(chain.values())
        self.candles: list[dict] = []
        self.cur: dict | None = None
        self.spot = self.open = None
        self.fut = self.atp = None              # index futures LTP and VWAP
        self.eq_atp = None                      # stock VWAP straight from the cash market
        self.tw_n = 0                           # time-weighted fallback when no volume source exists
        self.tw_sum = 0.0
        self.ag = self.al = 1.0
        self.quotes: dict[str, dict] = {}
        self.pos: dict | None = None
        self.cool = 0
        self.last_tick: dt.datetime | None = None
        self.ls = 0.0
        self.vwsrc = "futures VWAP" if kind == "index" else "VWAP"

    def note(self, msg, kind="info", bold="", now=None):
        self.pf.note(self.sym, msg, kind, bold, now)

    def atm(self, price: float | None = None) -> float | None:
        price = price or self.spot
        if not price or not self.strikes:
            return None
        i = bisect.bisect_left(self.strikes, price)
        near = self.strikes[max(0, i - 1):i + 1]
        return min(near, key=lambda k: abs(k - price))

    def window(self, n: int) -> list[float]:
        a = self.atm()
        if a is None:
            return []
        i = self.strikes.index(a)
        return self.strikes[max(0, i - n):i + n + 1]

    # ---------- history warm-up ----------
    def warmup(self, idx: list[tuple], vol: dict[int, tuple]):
        """idx: [(minute, o, h, l, c)] closed candles, oldest first.
        vol: {minute: (o, h, l, c, volume)} from futures (indices) or the stock itself, for VWAP."""
        pv = vv = 0.0
        basis = 0.0
        for m, o, h, l, c in idx:
            f = vol.get(m)
            if f and f[4]:
                pv += (f[1] + f[2] + f[3]) / 3 * f[4]
                vv += f[4]
                basis = f[3] - c if self.kind == "index" else 0.0
            if vv:
                vw = pv / vv - basis
            else:
                self.tw_n += 1
                self.tw_sum += c
                vw = self.tw_sum / self.tw_n
                self.vwsrc = "session average (no volume source)"
            self._push({"m": m, "o": o, "h": h, "l": l, "c": c}, vw, signal=False)
        if idx:
            self.open = idx[0][1]
            self.spot = idx[-1][4]

    # ---------- indicators ----------
    def _push(self, c: dict, vw: float, signal: bool = True):
        p = self.candles[-1] if self.candles else None
        c["vw"] = vw
        c["e9"] = c["c"] * 0.2 + p["e9"] * 0.8 if p else c["c"]
        c["e21"] = c["c"] * 2 / 22 + p["e21"] * 20 / 22 if p else c["c"]
        ch = c["c"] - p["c"] if p else 0.0
        self.ag = (self.ag * 13 + max(ch, 0)) / 14
        self.al = (self.al * 13 + max(-ch, 0)) / 14
        c["rsi"] = 100 - 100 / (1 + self.ag / (self.al or 1e-9))
        self.candles.append(c)
        if signal:
            self._signals(dt.datetime.now(IST))

    def _vwap_now(self, close: float) -> float:
        if self.kind == "stock" and self.eq_atp:
            self.vwsrc = "VWAP"
            return self.eq_atp
        if self.kind == "index" and self.atp and self.fut:
            self.vwsrc = "futures VWAP"
            return self.atp - (self.fut - close)        # futures VWAP shifted by the live basis
        self.tw_n += 1
        self.tw_sum += close
        self.vwsrc = "session average (no volume source)"
        return self.tw_sum / self.tw_n

    # ---------- live inputs (called under pf.lock) ----------
    def on_spot(self, ltp: float, atp: float | None = None):
        now = dt.datetime.now(IST)
        self.spot = ltp
        self.last_tick = now
        if atp:
            self.eq_atp = atp
        m = minute_of(now)
        if m < 0 or m >= DAY_MIN:
            return
        if self.open is None:
            self.open = ltp
        if self.cur is None:
            self.cur = {"m": m, "o": ltp, "h": ltp, "l": ltp, "c": ltp}
        elif m > self.cur["m"]:
            self._close_candle()
            self.cur = {"m": m, "o": ltp, "h": ltp, "l": ltp, "c": ltp}
        else:
            c = self.cur
            c["c"] = ltp
            c["h"] = max(c["h"], ltp)
            c["l"] = min(c["l"], ltp)
        if self.pos:
            self._manage(now)

    def on_future(self, ltp: float | None, atp: float | None):
        if ltp:
            self.fut = ltp
        if atp:
            self.atp = atp

    def on_option(self, key: str, q: dict):
        q["ts"] = dt.datetime.now(IST)
        self.quotes[key] = {**self.quotes.get(key, {}), **{k: v for k, v in q.items() if v is not None}}
        if self.pos and self.pos["key"] == key:
            self._manage(q["ts"])

    def heartbeat(self, now: dt.datetime):
        m = minute_of(now)
        if self.cur and m > self.cur["m"]:
            self._close_candle()
            self.cur = {"m": m, "o": self.spot, "h": self.spot, "l": self.spot, "c": self.spot} if m < DAY_MIN else None
        if self.pos:
            self._manage(now)
            if m >= DAY_MIN and self.pos:
                self._exit("Market closed", now)

    def _close_candle(self):
        c = self.cur
        self.cur = None
        self._push(c, self._vwap_now(c["c"]))

    # ---------- strategy ----------
    def _signals(self, now: dt.datetime):
        a = self.candles
        if len(a) < 2:
            return
        c, p = a[-1], a[-2]
        up = p["e9"] <= p["e21"] and c["e9"] > c["e21"]
        dn = p["e9"] >= p["e21"] and c["e9"] < c["e21"]
        P = self.pf.P
        if self.pos:
            q = self.pos
            q["bars"] += 1
            if (q["type"] == "CE" and dn) or (q["type"] == "PE" and up):
                return self._exit(f"Opposite signal: EMA9 {c['e9']:,.2f} crossed {'below' if dn else 'above'} EMA21 {c['e21']:,.2f}, so the trend behind the {q['type']} has flipped", now)
            bid = self._bid(q)
            if q["bars"] >= P["tbars"] and bid is not None and (bid - q["entry"]) / q["entry"] < 0.01:
                self._exit(f"Time stop: held {q['bars']} min for only {(bid - q['entry']) / q['entry'] * 100:+.1f}%, theta is costing more than the move is paying", now)
            return
        if self.cool > 0:
            self.cool -= 1
        if not (up or dn):
            return
        head = f"{'Bullish' if up else 'Bearish'} cross at {c['c']:,.2f} (EMA9 {c['e9']:,.2f}, EMA21 {c['e21']:,.2f}). Skipped: "
        rej = lambda r: self.note(head + r, "skip", now=now)
        if len(a) < 22:
            return rej("indicators still warming up")
        if c["m"] + 1 >= LAST_ENTRY:
            return rej("after 15:00, too late in the session for a new scalp")
        if self.cool > 0:
            return rej(f"cooling off {self.cool} more min after the last exit")
        why_not = self.pf.gate(self.sym)
        if why_not:
            return rej(why_not)
        if P["vwapf"] and (c["c"] <= c["vw"] if up else c["c"] >= c["vw"]):
            return rej(f"price is {'below' if up else 'above'} {self.vwsrc} {c['vw']:,.2f}, the cross fights the session's average price")
        r = c["rsi"]
        if P["rsif"] and ((r < 50 or r > 72) if up else (r > 50 or r < 28)):
            late = r > 72 if up else r < 28
            return rej(f"RSI {r:.0f} is outside the {'50–72' if up else '28–50'} band ({'stretched, late to chase' if late else 'not enough momentum'})")
        typ = "CE" if up else "PE"
        k = self.atm()
        key = self.chain.get((k, typ))
        q = self.quotes.get(key or "")
        if not key or not q or not q.get("ltp"):
            return rej(f"no live quote yet for the {k:g} {typ}")
        if (now - q["ts"]).total_seconds() > STALE_S:
            return rej(f"the {k:g} {typ} quote is {int((now - q['ts']).total_seconds())}s old")
        bid, ask = q.get("bid") or 0, q.get("ask") or 0
        if bid > 0 and ask > 0 and (ask - bid) / ask * 100 > P["maxspread"]:
            return rej(f"the {k:g} {typ} spread is {ask - bid:.2f} ({(ask - bid) / ask * 100:.1f}% of {ask:.2f}), wider than the {P['maxspread']}% limit")
        fill = ask if ask else r05(q["ltp"] + 0.10)
        lots = int(P["budget"] // (fill * self.lot))
        if lots < 1:
            return rej(f"one lot of the {k:g} {typ} costs {inr(fill * self.lot)} ({self.lot} × {fill:.2f}), above the {inr(P['budget'])} budget per trade")
        self._enter(typ, k, key, q, c, fill, lots, now)

    def _enter(self, typ, k, key, q, c, fill, lots, now):
        P = self.pf.P
        qty = lots * self.lot
        st, tg = r05(fill * (1 - P["sl"] / 100)), r05(fill * (1 + P["tgt"] / 100))
        side = "above" if typ == "CE" else "below"
        facts = []
        if q.get("bid"):
            facts.append(f"bid {q['bid']:.2f}")
        if q.get("delta") is not None:
            facts.append(f"delta {q['delta']:.2f}")
        if q.get("iv"):
            facts.append(f"IV {q['iv']:.1f}%")
        why = (f"EMA9 {c['e9']:,.2f} crossed {side} EMA21 {c['e21']:,.2f}; price {c['c']:,.2f} is {abs(c['c'] - c['vw']):,.2f} {side} {self.vwsrc} {c['vw']:,.2f}; "
               f"RSI {c['rsi']:.0f} confirms momentum. Bought {lots} lot{'s' if lots > 1 else ''} of the ATM {k:g} {typ} ({self.expiry}) at the live {'ask' if q.get('ask') else 'LTP'} {fill:.2f}"
               + (f" ({', '.join(facts)})" if facts else "") + f", {inr(fill * qty)} of premium. "
               f"Stop {P['sl']}% at {st:.2f}, target {P['tgt']}% at {tg:.2f}, {P['tgt'] / P['sl']:.1f}R.")
        self.pos = {"sym": self.sym, "type": typ, "k": k, "key": key, "lots": lots, "qty": qty, "entry": fill, "stop": st, "tgt": tg,
                    "peak": fill, "trail": False, "bars": 0, "ei": len(self.candles) - 1, "es": c["c"], "tin": hms(now),
                    "d": q.get("delta") or 0, "ltp": fill, "why": why}
        self.ls = st
        self.note(why, "buy", f"BUY {qty} {self.sym} {k:g} {typ} @ {fill:.2f}.", now)

    def _bid(self, p) -> float | None:
        q = self.quotes.get(p["key"])
        if not q:
            return None
        if q.get("bid"):
            return q["bid"]
        return r05(q["ltp"] - 0.10) if q.get("ltp") else None

    def _manage(self, now):
        p, P = self.pos, self.pf.P
        bid = self._bid(p)
        if bid is None:
            return
        q = self.quotes[p["key"]]
        p["ltp"] = bid
        if q.get("delta") is not None:
            p["d"] = q["delta"]
        p["peak"] = max(p["peak"], bid)
        if p["peak"] >= p["entry"] * (1 + P["trig"] / 100):
            ns = r05(p["peak"] * (1 - P["gap"] / 100))
            if ns > p["stop"]:
                if not p["trail"]:
                    p["trail"] = True
                    self.note(f"Trail armed: premium reached {p['peak']:.2f} ({(p['peak'] / p['entry'] - 1) * 100:+.1f}%), stop lifted from {p['stop']:.2f} to {ns:.2f}"
                              + (", the trade can no longer lose on premium" if ns >= p["entry"] else ""), now=now)
                    self.ls = ns
                elif (ns - self.ls) / p["entry"] >= 0.02:
                    self.note(f"Trail: stop raised to {ns:.2f}, {P['gap']}% under the {p['peak']:.2f} peak", now=now)
                    self.ls = ns
                p["stop"] = ns
        if bid >= p["tgt"]:
            return self._exit(f"Target hit: bid {bid:.2f} reached the {p['tgt']:.2f} target, scalp booked", now)
        if bid <= p["stop"]:
            return self._exit(f"Trailing stop hit at {bid:.2f}, {(1 - bid / p['peak']) * 100:.1f}% off the {p['peak']:.2f} peak, profit locked" if p["trail"]
                              else f"Stop loss hit: bid {bid:.2f} fell through the {p['stop']:.2f} stop, loss cut as planned", now)
        if minute_of(now) >= SQUARE_OFF:
            return self._exit("Square-off at 15:15, no position carried into the close", now)

    def _exit(self, reason: str, now):
        p = self.pos
        px = self._bid(p) or p["ltp"]
        pts = px - p["entry"]
        chg = charges(p["entry"], px, p["qty"], self.bse)
        t = {"sym": self.sym, "type": p["type"], "k": p["k"], "key": p["key"], "expiry": self.expiry, "lots": p["lots"], "qty": p["qty"],
             "entry": p["entry"], "exit": px, "pts": pts, "chg": chg, "net": pts * p["qty"] - chg, "tin": p["tin"], "tout": hms(now),
             "ei": p["ei"], "es": p["es"], "xi": len(self.candles), "xs": self.spot, "why": p["why"], "out": reason}
        self.pos = None
        self.cool = 2
        self.pf.record(t, now)
        self.note(f"{reason}. {sgn(pts)} pts ({pts / p['entry'] * 100:+.1f}%), net {inr(t['net'])} after {inr(chg)} charges.", "win" if t["net"] >= 0 else "loss",
                  f"SELL {t['qty']} {self.sym} {t['k']:g} {t['type']} @ {px:.2f}.", now)

    # ---------- views ----------
    def iv(self):
        k = self.atm()
        ivs = [self.quotes.get(self.chain.get((k, t), ""), {}).get("iv") for t in ("CE", "PE")]
        ivs = [v for v in ivs if v]
        return sum(ivs) / len(ivs) if ivs else None

    def summary(self, now: dt.datetime) -> dict:
        c = self.candles[-1] if self.candles else None
        p = self.pos
        mine = [t for t in self.pf.trades if t["sym"] == self.sym]
        return {"sym": self.sym, "name": self.name, "kind": self.kind, "spot": self.spot, "open": self.open,
                "e9": c and c["e9"], "e21": c and c["e21"], "vw": c and c["vw"], "rsi": c and c["rsi"],
                "pos": p and {"type": p["type"], "k": p["k"], "entry": p["entry"], "ltp": p["ltp"], "qty": p["qty"]},
                "trades": len(mine), "net": sum(t["net"] for t in mine), "on": self.sym not in self.pf.disabled,
                "stale": self.last_tick is None or (now - self.last_tick).total_seconds() > 60}

    def detail(self, now: dt.datetime) -> dict:
        return {"sel": self.sym, "name": self.name, "spot": self.spot, "open": self.open, "iv": self.iv(), "candles": self.candles,
                "cur": self.cur, "pos": self.pos, "cool": self.cool, "lot": self.lot, "expiry": self.expiry, "vwsrc": self.vwsrc,
                "stale": self.last_tick is None or (now - self.last_tick).total_seconds() > 15}
