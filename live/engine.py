"""Scalping strategy and paper broker driven by live ticks.

Same rules as the browser simulator: buy the ATM CE on a bullish EMA 9/21
cross, the ATM PE on a bearish one, only when price agrees with VWAP and RSI
shows momentum. Every decision is logged with its reason. No orders are ever
sent to the broker: fills are simulated at the live bid/ask.
"""
from __future__ import annotations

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
STALE_S = 10           # option quote older than this is not traded on

DEFAULTS = {"lots": 1, "sl": 12, "tgt": 20, "trig": 10, "gap": 6, "tbars": 8,
            "maxt": 12, "dll": 15000, "vwapf": True, "rsif": True, "maxspread": 1.5}


def minute_of(t: dt.datetime) -> int:
    return t.hour * 60 + t.minute - (9 * 60 + 15)


def hms(t: dt.datetime) -> str:
    return t.strftime("%H:%M:%S")


def inr(x: float) -> str:
    s = f"{abs(round(x)):,}"
    return ("−" if x < 0 else "") + "₹" + s


def sgn(x: float) -> str:
    return ("+" if x > 0 else "−" if x < 0 else "") + f"{abs(x):.2f}"


def r05(x: float) -> float:
    return max(0.05, round(x * 20) / 20)


class Engine:
    def __init__(self, lot: int, step: int, expiry: str, logdir: Path, settings: dict):
        self.lock = threading.RLock()
        self.P = {**DEFAULTS, **settings}
        self.lot, self.step, self.expiry = lot, step, expiry
        self.date = dt.datetime.now(IST).date()
        self.dir = logdir / self.date.isoformat()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.candles: list[dict] = []
        self.cur: dict | None = None
        self.spot = self.open = None
        self.fut = self.atp = None
        self.ag = self.al = 1.0
        self.quotes: dict[str, dict] = {}       # instrument_key -> live quote
        self.chain: dict[tuple, str] = {}       # (strike, "CE"/"PE") -> instrument_key
        self.pos: dict | None = None
        self.trades: list[dict] = []
        self.log: list[dict] = []
        self.cool = 0
        self.halt = False
        self.run = True
        self.ended = False
        self.status = "Starting"
        self.last_tick: dt.datetime | None = None
        self.ls = 0.0

    # ---------- logging ----------
    def note(self, msg: str, kind: str = "info", bold: str = "", now: dt.datetime | None = None):
        now = now or dt.datetime.now(IST)
        e = {"t": hms(now), "b": bold, "m": msg, "c": kind}
        self.log.insert(0, e)
        del self.log[600:]
        with open(self.dir / "decisions.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"date": self.date.isoformat(), **e}, ensure_ascii=False) + "\n")

    def _write_trade(self, t: dict):
        path = self.dir / "trades.csv"
        new = not path.exists()
        cols = ["n", "tin", "tout", "k", "type", "key", "qty", "entry", "exit", "pts", "chg", "net", "why", "out"]
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: (round(v, 2) if isinstance(v, float) else v) for k, v in t.items()})

    # ---------- history warm-up ----------
    def warmup(self, idx: list[tuple], fut: dict[int, tuple]):
        """idx: [(minute, o, h, l, c)] oldest first, closed candles only.
        fut: {minute: (o, h, l, c, vol)} for futures VWAP."""
        pv = vv = 0.0
        basis = 0.0
        for m, o, h, l, c in idx:
            f = fut.get(m)
            if f:
                pv += (f[1] + f[2] + f[3]) / 3 * f[4]
                vv += f[4]
                basis = f[3] - c
            vw = (pv / vv - basis) if vv else c
            self._push({"m": m, "o": o, "h": h, "l": l, "c": c}, vw, signal=False)
        if idx:
            self.open = idx[0][1]
            self.spot = idx[-1][4]
            self.note(f"Loaded {len(idx)} one-minute candles from Upstox to warm up EMA, RSI and VWAP. Signals are taken only from live candles.")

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
        if self.atp and self.fut:
            return self.atp - (self.fut - close)        # futures VWAP, shifted by the live basis
        return self.candles[-1]["vw"] if self.candles else close

    # ---------- live inputs ----------
    def on_index(self, ltp: float):
        now = dt.datetime.now(IST)
        with self.lock:
            self.spot = ltp
            self.last_tick = now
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
        with self.lock:
            if ltp:
                self.fut = ltp
            if atp:
                self.atp = atp

    def on_option(self, key: str, q: dict):
        with self.lock:
            q["ts"] = dt.datetime.now(IST)
            self.quotes[key] = {**self.quotes.get(key, {}), **{k: v for k, v in q.items() if v is not None}}
            if self.pos and self.pos["key"] == key:
                self._manage(q["ts"])

    def heartbeat(self):
        """Called every second: closes candles on the clock even without ticks, squares off, ends the day."""
        now = dt.datetime.now(IST)
        with self.lock:
            m = minute_of(now)
            if self.cur and m > self.cur["m"]:
                self._close_candle()
                self.cur = {"m": m, "o": self.spot, "h": self.spot, "l": self.spot, "c": self.spot} if m < DAY_MIN else None
            if self.pos:
                self._manage(now)
            if m >= DAY_MIN and not self.ended and (self.candles or self.trades):
                self._end_day(now)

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
        if self.pos:
            q = self.pos
            q["bars"] += 1
            if (q["type"] == "CE" and dn) or (q["type"] == "PE" and up):
                return self._exit(f"Opposite signal: EMA9 {c['e9']:,.1f} crossed {'below' if dn else 'above'} EMA21 {c['e21']:,.1f}, so the trend behind the {q['type']} has flipped", now)
            bid = self._bid(q)
            if q["bars"] >= self.P["tbars"] and bid is not None and bid - q["entry"] < 2:
                self._exit(f"Time stop: held {q['bars']} min for only {sgn(bid - q['entry'])} pts, theta is costing more than the move is paying", now)
            return
        if self.cool > 0:
            self.cool -= 1
        if not (up or dn) or not self.run:
            return
        head = f"{'Bullish' if up else 'Bearish'} cross at {c['c']:,.1f} (EMA9 {c['e9']:,.1f}, EMA21 {c['e21']:,.1f}). Skipped: "
        rej = lambda r: self.note(head + r, "skip", now=now)
        P = self.P
        if len(a) < 22:
            return rej("indicators still warming up")
        if c["m"] + 1 >= LAST_ENTRY:
            return rej("after 15:00, too late in the session for a new scalp")
        if self.halt:
            return rej(f"daily loss limit of {inr(P['dll'])} already hit")
        if len(self.trades) >= P["maxt"]:
            return rej(f"the {P['maxt']}-trade daily cap is reached")
        if self.cool > 0:
            return rej(f"cooling off {self.cool} more min after the last exit")
        if P["vwapf"] and (c["c"] <= c["vw"] if up else c["c"] >= c["vw"]):
            return rej(f"spot is {'below' if up else 'above'} VWAP {c['vw']:,.1f}, the cross fights the session's average price")
        r = c["rsi"]
        if P["rsif"] and ((r < 50 or r > 72) if up else (r > 50 or r < 28)):
            late = r > 72 if up else r < 28
            return rej(f"RSI {r:.0f} is outside the {'50–72' if up else '28–50'} band ({'stretched, late to chase' if late else 'not enough momentum'})")
        typ = "CE" if up else "PE"
        k = round(self.spot / self.step) * self.step
        key = self.chain.get((k, typ))
        q = self.quotes.get(key or "")
        if not key or not q or not q.get("ltp"):
            return rej(f"no live quote yet for the {k} {typ}")
        if (now - q["ts"]).total_seconds() > STALE_S:
            return rej(f"the {k} {typ} quote is {int((now - q['ts']).total_seconds())}s old")
        bid, ask = q.get("bid") or 0, q.get("ask") or 0
        if bid > 0 and ask > 0 and ask - bid > P["maxspread"]:
            return rej(f"the {k} {typ} spread is {ask - bid:.2f} pts ({bid:.2f} / {ask:.2f}), wider than the {P['maxspread']} pt limit")
        self._enter(typ, k, key, q, c, now)

    def _enter(self, typ, k, key, q, c, now):
        P = self.P
        fill = q["ask"] if q.get("ask") else r05(q["ltp"] + 0.10)
        qty = P["lots"] * self.lot
        st, tg = r05(fill - P["sl"]), r05(fill + P["tgt"])
        d = q.get("delta")
        iv = q.get("iv")
        side = "above" if typ == "CE" else "below"
        facts = []
        if q.get("bid"):
            facts.append(f"bid {q['bid']:.2f}")
        if d is not None:
            facts.append(f"delta {d:.2f}")
        if iv:
            facts.append(f"IV {iv:.1f}%")
        why = (f"EMA9 {c['e9']:,.1f} crossed {side} EMA21 {c['e21']:,.1f}; spot {c['c']:,.1f} is {abs(c['c'] - c['vw']):,.1f} pts {side} VWAP {c['vw']:,.1f}; "
               f"RSI {c['rsi']:.0f} confirms momentum. Bought the ATM {k} {typ} at the live {'ask' if q.get('ask') else 'LTP'} {fill:.2f}"
               + (f" ({', '.join(facts)})" if facts else "") + ". "
               f"Risking {P['sl']} pts to {st:.2f} for {P['tgt']} pts to {tg:.2f}, {P['tgt'] / P['sl']:.1f}R.")
        self.pos = {"type": typ, "k": k, "key": key, "qty": qty, "entry": fill, "stop": st, "tgt": tg, "peak": fill,
                    "trail": False, "bars": 0, "ei": len(self.candles) - 1, "es": c["c"], "tin": hms(now),
                    "d": d or 0, "ltp": fill, "why": why}
        self.ls = st
        self.note(why, "buy", f"BUY {qty} NIFTY {k} {typ} @ {fill:.2f}.", now)

    def _bid(self, p) -> float | None:
        q = self.quotes.get(p["key"])
        if not q:
            return None
        if q.get("bid"):
            return q["bid"]
        return r05(q["ltp"] - 0.10) if q.get("ltp") else None

    def _manage(self, now):
        p, P = self.pos, self.P
        bid = self._bid(p)
        if bid is None:
            return
        q = self.quotes[p["key"]]
        p["ltp"] = bid
        if q.get("delta") is not None:
            p["d"] = q["delta"]
        p["peak"] = max(p["peak"], bid)
        if p["peak"] >= p["entry"] + P["trig"]:
            ns = r05(p["peak"] - P["gap"])
            if ns > p["stop"]:
                if not p["trail"]:
                    p["trail"] = True
                    self.note(f"Trail armed: premium reached {p['peak']:.2f} (+{p['peak'] - p['entry']:.2f}), stop lifted from {p['stop']:.2f} to {ns:.2f}"
                              + (", the trade can no longer lose on premium" if ns >= p["entry"] else ""), now=now)
                    self.ls = ns
                elif ns - self.ls >= 2:
                    self.note(f"Trail: stop raised to {ns:.2f}, {P['gap']} pts under the {p['peak']:.2f} peak", now=now)
                    self.ls = ns
                p["stop"] = ns
        if bid >= p["tgt"]:
            return self._exit(f"Target hit: bid {bid:.2f} reached the {p['tgt']:.2f} target, scalp booked", now)
        if bid <= p["stop"]:
            return self._exit(f"Trailing stop hit at {bid:.2f}, {p['peak'] - bid:.2f} pts off the {p['peak']:.2f} peak, profit locked" if p["trail"]
                              else f"Stop loss hit: bid {bid:.2f} fell through the {p['stop']:.2f} stop, loss cut as planned", now)
        if minute_of(now) >= SQUARE_OFF:
            return self._exit("Square-off at 15:15, no position carried into the close", now)

    def _exit(self, reason: str, now):
        p = self.pos
        px = self._bid(p) or p["ltp"]
        pts = px - p["entry"]
        b, s = p["entry"] * p["qty"], px * p["qty"]
        ex = 0.0003503 * (b + s)
        sebi = (b + s) * 1e-6
        chg = 40 + 0.001 * s + ex + sebi + 0.00003 * b + 0.18 * (40 + ex + sebi)
        t = {"n": len(self.trades) + 1, "type": p["type"], "k": p["k"], "key": p["key"], "qty": p["qty"], "entry": p["entry"],
             "exit": px, "pts": pts, "chg": chg, "net": pts * p["qty"] - chg, "tin": p["tin"], "tout": hms(now),
             "ei": p["ei"], "es": p["es"], "xi": len(self.candles), "xs": self.spot, "why": p["why"], "out": reason}
        self.trades.append(t)
        self._write_trade(t)
        self.pos = None
        self.cool = 2
        self.note(f"{reason}. {sgn(pts)} pts, net {inr(t['net'])} after {inr(chg)} charges.", "win" if t["net"] >= 0 else "loss",
                  f"SELL {t['qty']} NIFTY {t['k']} {t['type']} @ {px:.2f}.", now)
        day = sum(x["net"] for x in self.trades)
        if not self.halt and day <= -self.P["dll"]:
            self.halt = True
            self.note(f"Daily loss limit hit at {inr(day)}. No new entries for the rest of the session.", "loss", now=now)

    def _end_day(self, now):
        if self.pos:
            self._exit("Market closed", now)
        self.ended = True
        net = sum(x["net"] for x in self.trades)
        self.note(f"Session closed at {self.spot:,.1f}. {len(self.trades)} trades, net {inr(net)}. Logs are in {self.dir}.", now=now)

    # ---------- controls ----------
    def set_run(self, run: bool):
        with self.lock:
            self.run = run
            self.note("Resumed: new entries allowed." if run else "Paused by user: no new entries, the open position is still managed.")

    def update_settings(self, s: dict):
        with self.lock:
            for k, v in s.items():
                if k in DEFAULTS:
                    self.P[k] = bool(v) if isinstance(DEFAULTS[k], bool) else type(DEFAULTS[k])(v)
            P = self.P
            self.note(f"Settings changed: {P['lots']} lots, SL {P['sl']}, target {P['tgt']}, trail +{P['trig']}/{P['gap']}, time stop {P['tbars']} min, "
                      f"cap {P['maxt']} trades, loss limit {inr(P['dll'])}, max spread {P['maxspread']}, VWAP filter {'on' if P['vwapf'] else 'off'}, RSI filter {'on' if P['rsif'] else 'off'}.")
            return dict(P)

    def atm_iv(self):
        if not self.spot:
            return None
        k = round(self.spot / self.step) * self.step
        ivs = [self.quotes.get(self.chain.get((k, t), ""), {}).get("iv") for t in ("CE", "PE")]
        ivs = [v for v in ivs if v]
        return sum(ivs) / len(ivs) if ivs else None

    def snapshot(self) -> dict:
        now = dt.datetime.now(IST)
        with self.lock:
            stale = self.last_tick is None or (now - self.last_tick).total_seconds() > 15
            m = minute_of(now)
            return {
                "live": True, "status": self.status, "stale": stale, "clock": hms(now),
                "marketOpen": 0 <= m < DAY_MIN, "nextIn": 60 - now.second,
                "spot": self.spot, "open": self.open, "fut": self.fut, "atp": self.atp, "iv": self.atm_iv(),
                "candles": self.candles, "cur": self.cur, "pos": self.pos, "trades": self.trades, "log": self.log[:250],
                "cool": self.cool, "halt": self.halt, "run": self.run, "ended": self.ended,
                "lot": self.lot, "expiry": self.expiry, "settings": self.P, "logdir": str(self.dir),
            }
