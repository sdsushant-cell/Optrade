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
import store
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
            "dll": 15000, "maxspread": 2.0, "vwapf": True, "rsif": True,
            "roomf": True, "room": 1.5, "pivotf": True, "cutoff": ""}
# roomf/room: skip a CE whose next resistance (or a PE whose next support) is closer than `room` ATRs.
# pivotf: second setup, pivot breakout on 5-minute candles; paper only, real orders never copy it.
# cutoff: "HH:MM" after which no new entry is taken ("" = none before the 15:00 limit).
PIVOT_TSTOP = 30       # minutes a pivot trade may sit under +1% before its time stop
SETTINGS_VERSION = 2
FEATURES = ["setup", "dir", "time", "minute", "spot", "e9", "e21", "ema_gap_pct", "vwap", "vwap_src", "vwap_dist_pct", "rsi", "candles",
            "atr", "room_atr", "room_lvl", "strike", "opt", "opt_ltp", "bid", "ask", "spread_pct", "delta", "iv", "quote_age_s"]
TRADE_COLS = (["n", "date", "setup", "sym", "kind", "tin", "tout", "k", "type", "expiry", "key", "lots", "qty", "entry", "exit", "pts", "ret_pct", "chg", "net",
               "mins_held", "bars", "mfe_pct", "mae_pct", "peak", "trough", "trail", "exit_code", "spot_in", "spot_out"]
              + [f"f_{k}" for k in FEATURES] + ["settings", "why", "out"])
SIGNAL_COLS = (["date", "setup", "sym", "kind", "lot", "expiry", "decision", "code", "reason"] + FEATURES
               + ["px0", "px5", "px10", "px15", "max15", "min15", "ret5_pct", "ret10_pct", "ret15_pct", "best15_pct", "worst15_pct", "settings"])
TRACK_MIN = 15         # how long the option is followed after every signal, taken or skipped   # v1 used points and lots for Nifty only


def cutoff_min(v: str) -> int | None:
    """Minutes after 09:15 for an "HH:MM" entry cut-off, or None if it is not a valid time in the session."""
    try:
        h, m = (int(x) for x in str(v).split(":"))
    except ValueError:
        return None
    x = h * 60 + m - (9 * 60 + 15)
    return x if 0 < x <= LAST_ENTRY else None


def pivots(ph: float, pl: float, pc: float) -> dict:
    """Classic floor pivots from the previous session, plus its high and low."""
    p = (ph + pl + pc) / 3
    return {"P": p, "R1": 2 * p - pl, "S1": 2 * p - ph, "R2": p + ph - pl, "S2": p - ph + pl, "PDH": ph, "PDL": pl}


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


def _paper_file(logdir: Path) -> Path:
    return logdir.parent / "paper.json"


def paper_on(logdir: Path, book: str) -> bool:
    """Whether paper trading is switched on for a screen (opt, us, in); remembered across restarts."""
    try:
        return bool(json.loads(_paper_file(logdir).read_text()).get(book, True))
    except (OSError, ValueError):
        return True


def save_paper_on(logdir: Path, book: str, on: bool):
    p = _paper_file(logdir)
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError):
        d = {}
    d[book] = bool(on)
    p.write_text(json.dumps(d))


class Portfolio:
    """Settings, limits and logs shared by every underlying."""

    def __init__(self, logdir: Path, settings: dict):
        self.lock = threading.RLock()
        if settings.get("v") != SETTINGS_VERSION:
            settings = {}
        self.P = {**DEFAULTS, **{k: v for k, v in settings.items() if k in DEFAULTS}}
        self.disabled: set[str] = set(settings.get("disabled", []))
        self.date = dt.datetime.now(IST).date()
        self.db = store.get(logdir.parent / "optrade.db")
        self.book = "opt"
        self.logroot = logdir
        self.run = paper_on(logdir, self.book)   # the Paper trading switch, remembered across restarts
        self.real = None            # broker.RealTrader when real orders are wired in; it copies Nifty trades to Upstox
        self.engines: dict[str, Engine] = {}
        # today's trades and decision log survive a restart: they are read back from the database
        self.trades: list[dict] = self.db.day_trades(self.book, self.date.isoformat())
        self.log: list[dict] = self.db.day_log(self.book, self.date.isoformat())
        self.halt = bool(self.trades) and sum(t.get("net") or 0 for t in self.trades) <= -self.P["dll"]
        self.ended = False
        self.status = "Starting"

    def settings_blob(self) -> dict:
        return {**self.P, "v": SETTINGS_VERSION, "disabled": sorted(self.disabled)}

    def note(self, sym: str, msg: str, kind: str = "info", bold: str = "", now: dt.datetime | None = None, data: dict | None = None):
        now = now or dt.datetime.now(IST)
        e = {"t": hms(now), "s": sym, "b": bold, "m": msg, "c": kind}
        self.log.insert(0, e)
        del self.log[1500:]
        self.db.add_decision(self.book, self.date.isoformat(), e, data)

    def signal_row(self, r: dict):
        self.db.add_signal(self.book, self.date.isoformat(), {k: r.get(k) for k in SIGNAL_COLS if k in r})

    def open_count(self) -> int:
        return sum(1 for e in self.engines.values() if e.pos)

    def gate_code(self, sym: str) -> str:
        return ("paused" if not self.run else "disabled" if sym in self.disabled else "loss_limit" if self.halt
                else "trade_cap" if len(self.trades) >= self.P["maxt"] else "max_open")

    def gate(self, sym: str) -> str | None:
        """Portfolio-level reason not to open a new position, or None."""
        P = self.P
        if not self.run:
            return "paper trading is switched off"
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
        self.db.add_trade(self.book, self.date.isoformat(), t)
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
                self.note("ALL", f"Session closed. {len(self.trades)} trades across {len({t['sym'] for t in self.trades})} instruments, net {inr(net)}. Saved to the log database.", now=now)

    def set_run(self, run: bool):
        with self.lock:
            self.run = run
            save_paper_on(self.logroot, self.book, run)
            self.note("ALL", "Paper trading switched ON: new entries allowed." if run else
                      "Paper trading switched OFF: no new entries until it is switched back on (kept across restarts); open positions are still managed to their exit."
                      + (" Real orders copy paper entries, so none will be sent either." if self.real and self.real.on else ""))

    def update_settings(self, s: dict) -> dict:
        with self.lock:
            for k, v in s.items():
                if k in DEFAULTS:
                    d = DEFAULTS[k]
                    if k == "cutoff":
                        v = str(v or "").strip()
                        if v and not cutoff_min(v):
                            continue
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
            room_txt = f"on, {P['room']:g} ATR" if P["roomf"] else "off"
            self.note("ALL", f"Settings changed: budget {inr(P['budget'])} a trade, stop {P['sl']}%, target {P['tgt']}%, trail at +{P['trig']}% with a {P['gap']}% gap, "
                             f"time stop {P['tbars']} min, max {P['maxopen']} open, cap {P['maxt']} trades, loss limit {inr(P['dll'])}, max spread {P['maxspread']}%, "
                             f"VWAP filter {'on' if P['vwapf'] else 'off'}, RSI filter {'on' if P['rsif'] else 'off'}, "
                             f"room filter {room_txt}, "
                             f"pivot breakout setup (paper only) {'on' if P['pivotf'] else 'off'}, "
                             f"entry cut-off {P['cutoff'] or 'none (15:00)'}"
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
        self.tracking: list[dict] = []          # signals whose option premium is followed for TRACK_MIN minutes
        self.levels: dict[str, float] = {}      # previous session's floor pivots, high and low
        self.c5: list[dict] = []                # 5-minute candles for the pivot breakout setup

    def set_levels(self, ph: float, pl: float, pc: float):
        if ph and pl and pc:
            self.levels = pivots(ph, pl, pc)

    def room(self, x: float, up: bool, atr: float, bars: list[dict]) -> tuple[float, str, float | None]:
        """Clear space from price x to the next resistance (up) or support, in ATRs: previous-day pivots and high/low,
        today's high/low and the swing high/low of the last 30 bars (bars excludes the signal bar)."""
        cands = list(self.levels.items())
        if bars:
            cands += [("day high", max(b["h"] for b in bars)), ("day low", min(b["l"] for b in bars)),
                      ("swing high", max(b["h"] for b in bars[-30:])), ("swing low", min(b["l"] for b in bars[-30:]))]
        ahead = [(v, k) for k, v in cands if (v > x if up else v < x)]
        if not ahead or not atr:
            return 99.0, "", None
        v, k = min(ahead) if up else max(ahead)
        return abs(v - x) / atr, k, v

    def note(self, msg, kind="info", bold="", now=None, data=None):
        self.pf.note(self.sym, msg, kind, bold, now, data)

    def watch_keys(self) -> set:
        return {r["key"] for r in self.tracking if r.get("key")}

    def _px(self, key) -> float | None:
        q = self.quotes.get(key or "")
        if not q:
            return None
        if q.get("bid") and q.get("ask"):
            return (q["bid"] + q["ask"]) / 2
        return q.get("ltp")

    def _features(self, c: dict, up: bool, now: dt.datetime) -> tuple[dict, str | None]:
        f = {"dir": "bull" if up else "bear", "time": hms(now), "minute": c["m"], "spot": c["c"], "e9": c["e9"], "e21": c["e21"],
             "ema_gap_pct": (c["e9"] - c["e21"]) / c["c"] * 100, "vwap": c["vw"], "vwap_src": self.vwsrc,
             "vwap_dist_pct": (c["c"] - c["vw"]) / c["c"] * 100 if c["vw"] else None, "rsi": c["rsi"], "candles": len(self.candles)}
        typ = "CE" if up else "PE"
        k = self.atm()
        key = self.chain.get((k, typ))
        q = self.quotes.get(key or "") or {}
        bid, ask = q.get("bid") or 0, q.get("ask") or 0
        f.update({"strike": k, "opt": typ, "opt_ltp": q.get("ltp"), "bid": bid or None, "ask": ask or None,
                  "spread_pct": (ask - bid) / ask * 100 if bid > 0 and ask > 0 else None, "delta": q.get("delta"), "iv": q.get("iv"),
                  "quote_age_s": (now - q["ts"]).total_seconds() if q.get("ts") else None})
        return f, key

    def _signal(self, f: dict, key, decision: str, code: str, reason: str, now: dt.datetime):
        """Log one EMA cross with the market at that moment, then follow its option for TRACK_MIN minutes."""
        if self.pf.real and f.get("setup", "ema") == "ema":
            self.pf.real.on_signal(self.sym, decision, code, reason, now, f.get("dir"), self.kind)
        r = {"date": self.pf.date.isoformat(), "sym": self.sym, "kind": self.kind, "lot": self.lot, "expiry": self.expiry,
             "decision": decision, "code": code, "reason": reason, **f, "settings": json.dumps(self.pf.settings_blob(), separators=(",", ":")),
             "key": key, "t0": now}
        px = self._px(key)
        if px:
            r["px0"] = r["max15"] = r["min15"] = px
            self.tracking.append(r)
        else:
            self.pf.signal_row(r)

    def _track(self, now: dt.datetime, flush: bool = False):
        keep = []
        for r in self.tracking:
            px = self._px(r["key"])
            mins = (now - r["t0"]).total_seconds() / 60
            if px:
                r["max15"], r["min15"] = max(r["max15"], px), min(r["min15"], px)
                for m in (5, 10, 15):
                    if mins >= m and f"px{m}" not in r:
                        r[f"px{m}"] = px
            if mins >= TRACK_MIN or flush:
                p0 = r["px0"]
                for m in (5, 10, 15):
                    if r.get(f"px{m}"):
                        r[f"ret{m}_pct"] = (r[f"px{m}"] / p0 - 1) * 100
                r["best15_pct"], r["worst15_pct"] = (r["max15"] / p0 - 1) * 100, (r["min15"] / p0 - 1) * 100
                self.pf.signal_row(r)
            else:
                keep.append(r)
        self.tracking = keep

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
        tr = max(c["h"] - c["l"], abs(c["h"] - p["c"]), abs(c["l"] - p["c"])) if p else c["h"] - c["l"]
        c["atr"] = (p["atr"] * 13 + tr) / 14 if p and p.get("atr") else tr
        self.candles.append(c)
        if signal:
            self._signals(dt.datetime.now(IST))
        if c["m"] % 5 == 4:
            self._push5(c, signal)

    def _push5(self, last: dict, signal: bool):
        """Close a 5-minute candle from the 1-minute ones that make it up."""
        g = [x for x in self.candles[-5:] if x["m"] // 5 == last["m"] // 5]
        p = self.c5[-1] if self.c5 else None
        b = {"m": g[0]["m"], "o": g[0]["o"], "h": max(x["h"] for x in g), "l": min(x["l"] for x in g), "c": last["c"], "vw": last["vw"]}
        b["e9"] = b["c"] * 0.2 + p["e9"] * 0.8 if p else b["c"]
        b["e21"] = b["c"] * 2 / 22 + p["e21"] * 20 / 22 if p else b["c"]
        tr = max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"])) if p else b["h"] - b["l"]
        b["atr"] = (p["atr"] * 13 + tr) / 14 if p else tr
        self.c5.append(b)
        if signal:
            self._pivot_signals(dt.datetime.now(IST))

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
        if self.tracking:
            self._track(now, flush=m >= DAY_MIN)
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
            if q.get("setup") == "pivot":         # managed on 5-minute candles; only its time stop counts minutes here
                bid = self._bid(q)
                if q["bars"] >= PIVOT_TSTOP and bid is not None and (bid - q["entry"]) / q["entry"] < 0.01:
                    self._exit(f"Time stop: held {q['bars']} min for only {(bid - q['entry']) / q['entry'] * 100:+.1f}%, theta is costing more than the move is paying", now)
                return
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
        if len(a) < 22:
            return self.note(head + "indicators still warming up", "skip", now=now, data={"code": "warmup"})
        f, fkey = self._features(c, up, now)
        rm = self.room(c["c"], up, c["atr"], a[:-1])
        f.update({"setup": "ema", "atr": c["atr"], "room_atr": rm[0] if rm[2] is not None else None, "room_lvl": rm[1] or None})

        def rej(r, code):
            self.note(head + r, "skip", now=now, data={"code": code, **f})
            self._signal(f, fkey, "skip", code, r, now)

        if c["m"] + 1 >= LAST_ENTRY:
            return rej("after 15:00, too late in the session for a new scalp", "late")
        co = cutoff_min(P["cutoff"]) if P["cutoff"] else None
        if co is not None and c["m"] + 1 >= co:
            return rej(f"after the {P['cutoff']} entry cut-off set in Settings", "cutoff")
        if self.cool > 0:
            return rej(f"cooling off {self.cool} more min after the last exit", "cooldown")
        why_not = self.pf.gate(self.sym)
        if why_not:
            return rej(why_not, self.pf.gate_code(self.sym))
        if P["vwapf"] and (c["c"] <= c["vw"] if up else c["c"] >= c["vw"]):
            return rej(f"price is {'below' if up else 'above'} {self.vwsrc} {c['vw']:,.2f}, the cross fights the session's average price", "vwap")
        r = c["rsi"]
        if P["rsif"] and ((r < 50 or r > 72) if up else (r > 50 or r < 28)):
            late = r > 72 if up else r < 28
            return rej(f"RSI {r:.0f} is outside the {'50–72' if up else '28–50'} band ({'stretched, late to chase' if late else 'not enough momentum'})",
                       "rsi_high" if late else "rsi_low")
        if P["roomf"] and rm[2] is not None and rm[0] < P["room"]:
            return rej(f"the next {'resistance' if up else 'support'} ({rm[1]} {rm[2]:,.2f}) is only {abs(rm[2] - c['c']):,.2f} away, {rm[0]:.1f} ATR, "
                       f"under the {P['room']:g} ATR of room asked for", "room")
        why = (f"EMA9 {c['e9']:,.2f} crossed {'above' if up else 'below'} EMA21 {c['e21']:,.2f}; price {c['c']:,.2f} is {abs(c['c'] - c['vw']):,.2f} "
               f"{'above' if up else 'below'} {self.vwsrc} {c['vw']:,.2f}; RSI {c['rsi']:.0f} confirms momentum"
               + (f"; next {'resistance' if up else 'support'} {rm[1]} {rm[2]:,.2f} is {rm[0]:.1f} ATR away" if rm[2] is not None else "") + ". ")
        self._try_enter(up, c, f, fkey, rej, why, "ema", now)

    def _pivot_signals(self, now: dt.datetime):
        """Second setup: a 5-minute close breaks through a pivot level with the trend (price on the VWAP side, 5-min EMA 9 over 21).
        Paper only: real orders never copy it. Its trades exit on the same premium stop, target and trail, on an opposite
        5-minute EMA cross, or after PIVOT_TSTOP minutes under +1%."""
        P, b5 = self.pf.P, self.c5
        if len(b5) < 2:
            return
        b, pb = b5[-1], b5[-2]
        if self.pos:
            q = self.pos
            if q.get("setup") == "pivot":
                if (q["type"] == "CE" and pb["e9"] >= pb["e21"] and b["e9"] < b["e21"]) or (q["type"] == "PE" and pb["e9"] <= pb["e21"] and b["e9"] > b["e21"]):
                    self._exit(f"Opposite signal: 5-min EMA9 {b['e9']:,.2f} crossed {'below' if q['type'] == 'CE' else 'above'} EMA21 {b['e21']:,.2f}, the breakout has failed", now)
            return
        if not P["pivotf"] or not self.levels or len(b5) < 22 or not self.candles:
            return
        hit = None
        for name, v in self.levels.items():
            if pb["c"] <= v < b["c"] and b["c"] > b["vw"] and b["e9"] > b["e21"]:
                hit = (True, name, v)
            elif pb["c"] >= v > b["c"] and b["c"] < b["vw"] and b["e9"] < b["e21"]:
                hit = (False, name, v)
        if not hit:
            return
        up, lname, lv = hit
        c = self.candles[-1]
        head = f"Pivot breakout ({'bullish' if up else 'bearish'}): 5-min close {b['c']:,.2f} broke {'above' if up else 'below'} {lname} {lv:,.2f}. Skipped: "
        f, fkey = self._features(c, up, now)
        rm = self.room(b["c"], up, b["atr"], b5[:-1])
        f.update({"setup": "pivot", "atr": b["atr"], "room_atr": rm[0] if rm[2] is not None else None, "room_lvl": rm[1] or None,
                  "e9": b["e9"], "e21": b["e21"], "ema_gap_pct": (b["e9"] - b["e21"]) / b["c"] * 100})

        def rej(r, code):
            self.note(head + r, "skip", now=now, data={"code": code, **f})
            self._signal(f, fkey, "skip", code, r, now)

        if c["m"] + 1 >= LAST_ENTRY:
            return rej("after 15:00, too late in the session for a new trade", "late")
        if self.cool > 0:
            return rej(f"cooling off {self.cool} more min after the last exit", "cooldown")
        why_not = self.pf.gate(self.sym)
        if why_not:
            return rej(why_not, self.pf.gate_code(self.sym))
        if P["roomf"] and rm[2] is not None and rm[0] < P["room"]:
            return rej(f"the next {'resistance' if up else 'support'} ({rm[1]} {rm[2]:,.2f}) is only {rm[0]:.1f} ATR (5-min) away, "
                       f"under the {P['room']:g} ATR of room asked for", "room")
        why = (f"Pivot breakout (paper only): the 5-min candle closed at {b['c']:,.2f}, {'above' if up else 'below'} {lname} {lv:,.2f}, "
               f"with price {'above' if up else 'below'} {self.vwsrc} {b['vw']:,.2f} and 5-min EMA9 {b['e9']:,.2f} {'over' if up else 'under'} EMA21 {b['e21']:,.2f}"
               + (f"; next {'resistance' if up else 'support'} {rm[1]} {rm[2]:,.2f} is {rm[0]:.1f} ATR away" if rm[2] is not None else "") + ". ")
        self._try_enter(up, c, f, fkey, rej, why, "pivot", now)

    def _try_enter(self, up, c, f, fkey, rej, why, setup, now):
        P = self.pf.P
        typ = "CE" if up else "PE"
        k = self.atm()
        key = self.chain.get((k, typ))
        q = self.quotes.get(key or "")
        if not key or not q or not q.get("ltp"):
            return rej(f"no live quote yet for the {k:g} {typ}", "no_quote")
        if (now - q["ts"]).total_seconds() > STALE_S:
            return rej(f"the {k:g} {typ} quote is {int((now - q['ts']).total_seconds())}s old", "stale_quote")
        bid, ask = q.get("bid") or 0, q.get("ask") or 0
        if bid > 0 and ask > 0 and (ask - bid) / ask * 100 > P["maxspread"]:
            return rej(f"the {k:g} {typ} spread is {ask - bid:.2f} ({(ask - bid) / ask * 100:.1f}% of {ask:.2f}), wider than the {P['maxspread']}% limit", "spread")
        fill = ask if ask else r05(q["ltp"] + 0.10)
        lots = int(P["budget"] // (fill * self.lot))
        if lots < 1:
            return rej(f"one lot of the {k:g} {typ} costs {inr(fill * self.lot)} ({self.lot} × {fill:.2f}), above the {inr(P['budget'])} budget per trade", "budget")
        self._enter(typ, k, key, q, c, fill, lots, now, f, why, setup)
        self._signal(f, fkey, "taken", "taken", "entered", now)

    def _enter(self, typ, k, key, q, c, fill, lots, now, f=None, why="", setup="ema"):
        P = self.pf.P
        qty = lots * self.lot
        st, tg = r05(fill * (1 - P["sl"] / 100)), r05(fill * (1 + P["tgt"] / 100))
        facts = []
        if q.get("bid"):
            facts.append(f"bid {q['bid']:.2f}")
        if q.get("delta") is not None:
            facts.append(f"delta {q['delta']:.2f}")
        if q.get("iv"):
            facts.append(f"IV {q['iv']:.1f}%")
        why = (why + f"Bought {lots} lot{'s' if lots > 1 else ''} of the ATM {k:g} {typ} ({self.expiry}) at the live {'ask' if q.get('ask') else 'LTP'} {fill:.2f}"
               + (f" ({', '.join(facts)})" if facts else "") + f", {inr(fill * qty)} of premium. "
               f"Stop {P['sl']}% at {st:.2f}, target {P['tgt']}% at {tg:.2f}, {P['tgt'] / P['sl']:.1f}R.")
        self.pos = {"sym": self.sym, "type": typ, "k": k, "key": key, "lots": lots, "qty": qty, "entry": fill, "stop": st, "tgt": tg,
                    "peak": fill, "trail": False, "bars": 0, "ei": len(self.candles) - 1, "es": c["c"], "tin": hms(now),
                    "d": q.get("delta") or 0, "ltp": fill, "why": why, "trough": fill, "t0": now,
                    "f": f or {}, "settings": self.pf.settings_blob(), "setup": setup}
        self.ls = st
        self.note(why, "buy", f"BUY {qty} {self.sym} {k:g} {typ} @ {fill:.2f}." + (" [pivot, paper only]" if setup == "pivot" else ""), now,
                  {"code": "entry", "lots": lots, "qty": qty, "fill": fill, "stop": st, "target": tg, **(f or {})})
        if self.pf.real and setup == "ema":
            self.pf.real.on_entry(self, self.pos, now)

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
        p["trough"] = min(p.get("trough", bid), bid)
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
                if self.pf.real:
                    self.pf.real.on_stop(self, p)
        if bid >= p["tgt"]:
            return self._exit(f"Target hit: bid {bid:.2f} reached the {p['tgt']:.2f} target, scalp booked", now)
        if bid <= p["stop"]:
            return self._exit(f"Trailing stop hit at {bid:.2f}, {(1 - bid / p['peak']) * 100:.1f}% off the {p['peak']:.2f} peak" + (", profit locked" if bid >= p["entry"] else ", the premium gapped through the trail") if p["trail"]
                              else f"Stop loss hit: bid {bid:.2f} fell through the {p['stop']:.2f} stop, loss cut as planned", now)
        if minute_of(now) >= SQUARE_OFF:
            return self._exit("Square-off at 15:15, no position carried into the close", now)

    def _exit(self, reason: str, now):
        p = self.pos
        px = self._bid(p) or p["ltp"]
        pts = px - p["entry"]
        chg = charges(p["entry"], px, p["qty"], self.bse)
        code = next((c for w, c in (("Target", "target"), ("Trailing stop", "trail_stop"), ("Stop loss", "stop"), ("Time stop", "time_stop"),
                                    ("Opposite", "opposite"), ("Square-off", "square_off"), ("Market closed", "close")) if reason.startswith(w)), "other")
        peak, trough = max(p["peak"], px), min(p.get("trough", px), px)
        t = {"sym": self.sym, "setup": p.get("setup", "ema"), "type": p["type"], "k": p["k"], "key": p["key"], "expiry": self.expiry, "lots": p["lots"], "qty": p["qty"],
             "entry": p["entry"], "exit": px, "pts": pts, "chg": chg, "net": pts * p["qty"] - chg, "tin": p["tin"], "tout": hms(now),
             "ei": p["ei"], "es": p["es"], "xi": len(self.candles), "xs": self.spot, "why": p["why"], "out": reason,
             "date": self.pf.date.isoformat(), "kind": self.kind, "ret_pct": pts / p["entry"] * 100,
             "mins_held": (now - p["t0"]).total_seconds() / 60 if p.get("t0") else None, "bars": p["bars"],
             "mfe_pct": (peak / p["entry"] - 1) * 100, "mae_pct": (trough / p["entry"] - 1) * 100, "peak": peak, "trough": trough,
             "trail": p["trail"], "exit_code": code, "spot_in": p["es"], "spot_out": self.spot, "f": p.get("f"), "settings": p.get("settings")}
        if self.pf.real:
            self.pf.real.on_exit(self, p, reason)
        self.pos = None
        self.cool = 2
        self.pf.record(t, now)
        self.note(f"{reason}. {sgn(pts)} pts ({pts / p['entry'] * 100:+.1f}%), net {inr(t['net'])} after {inr(chg)} charges.", "win" if t["net"] >= 0 else "loss",
                  f"SELL {t['qty']} {self.sym} {t['k']:g} {t['type']} @ {px:.2f}.", now,
                  {"code": "exit_" + code, "exit": px, "pts": pts, "net": t["net"], "charges": chg, "mfe_pct": t["mfe_pct"], "mae_pct": t["mae_pct"],
                   "mins_held": t["mins_held"]})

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
