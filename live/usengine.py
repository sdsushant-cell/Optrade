"""US stock intraday scalper: paper trading on live Yahoo prices.

The same rules as the options scalper, traded on the stock itself: on a bullish EMA 9/21 cross on 1-minute
candles go long, on a bearish one go short (if shorts are on), only when price agrees with VWAP and RSI shows
momentum. Stops, targets and the trail are % of the stock price. Sizes come from a dollar budget per trade.
Session 09:30-16:00 New York time; last entry 15:30, square-off 15:50. No orders are ever sent anywhere.
"""
from __future__ import annotations

import store
import datetime as dt
import json
import logging
import math
import threading
import time
from pathlib import Path

from usfeed import UNIVERSE, ET, Refused, Stream, Yahoo, market_state, rank

log = logging.getLogger("us")
DAY_MIN = 390          # 09:30 to 16:00
LAST_ENTRY = 360       # 15:30
SQUARE_OFF = 380       # 15:50
STALE_S = 15           # a bid/ask older than this is not used for a fill
SLIP = 0.0002          # 2 bps each side when no live bid/ask is known

DEFAULTS = {"budget": 10000, "sl": 0.5, "tgt": 1.0, "trig": 0.5, "gap": 0.3, "tbars": 15, "maxt": 40, "maxopen": 4,
            "dll": 500, "maxspread": 0.15, "vwapf": True, "rsif": True, "shorts": True, "frac": False}
SETTINGS_VERSION = 1
FEATURES = ["dir", "time", "minute", "price", "e9", "e21", "ema_gap_pct", "vwap", "vwap_dist_pct", "rsi", "candles", "bid", "ask",
            "spread_pct", "beta", "range_pct", "quote_age_s", "src"]
TRADE_COLS = (["n", "date", "sym", "side", "tin", "tout", "qty", "entry", "exit", "pts", "ret_pct", "chg", "net", "mins_held", "bars",
               "mfe_pct", "mae_pct", "peak", "trough", "trail", "exit_code"] + [f"f_{k}" for k in FEATURES] + ["settings", "why", "out"])
SIGNAL_COLS = (["date", "sym", "decision", "code", "reason"] + FEATURES
               + ["px0", "px5", "px10", "px15", "ret5_pct", "ret10_pct", "ret15_pct", "best15_pct", "worst15_pct", "settings"])


def minute_of(t: dt.datetime) -> int:
    t = t.astimezone(ET)
    return t.hour * 60 + t.minute - 570


def hms(t: dt.datetime) -> str:
    return t.astimezone(ET).strftime("%H:%M:%S")


def usd(x: float) -> str:
    return ("−" if x < 0 else "") + f"${abs(x):,.0f}"


FRAC_DP = 4            # fractional quantities to 0.0001 share, as most fractional brokers allow
FRAC_MIN = 1.0         # and at least $1 notional


def fq(q: float) -> str:
    """Share quantity for display: whole numbers as they are, fractions to 4 places."""
    return f"{q:,.0f}" if float(q).is_integer() else f"{q:,.4f}".rstrip("0")


def c2(x: float) -> float:
    return round(x + 1e-9, 2)


def charges(entry: float, exit_: float, qty: int, side: str) -> float:
    """Regulatory fees on the sell leg (SEC fee and FINRA TAF); commission-free broker assumed."""
    sell = (exit_ if side == "long" else entry) * qty
    return sell * 0.0000278 + min(qty * 0.000166, 8.30)


class Market:
    """What differs between markets: clock, session, tick, money, fees and default settings."""

    def __init__(self, code, tz, open_min, day_min, last_entry, square_off, tick, cur, cur_locale, charges, defaults, fee_word, name):
        self.code, self.tz, self.open_min, self.day_min = code, tz, open_min, day_min
        self.last_entry, self.square_off, self.tick, self.cur = last_entry, square_off, tick, cur
        self.locale, self.charges, self.defaults, self.fee_word, self.name = cur_locale, charges, defaults, fee_word, name

    def minute(self, t: dt.datetime) -> int:
        t = t.astimezone(self.tz)
        return t.hour * 60 + t.minute - self.open_min

    def hms(self, t: dt.datetime) -> str:
        return t.astimezone(self.tz).strftime("%H:%M:%S")

    def hm(self, m: int) -> str:
        t = self.open_min + m
        return f"{t // 60:02d}:{t % 60:02d}"

    def money(self, x: float) -> str:
        """Whole amounts without decimals ($10,000), anything with cents or paise to 2 decimals ($0.37, −$12.50)."""
        ax = round(abs(x), 2)
        frac = ax != int(ax)
        n = f"{ax:,.2f}" if frac else f"{ax:,.0f}"
        if self.locale == "en-IN" and ax >= 1e5:        # 12,34,567 grouping
            w = str(int(ax))
            n = ",".join([w[:-3][::-1][i:i + 2][::-1] for i in range(0, len(w[:-3]), 2)][::-1]) + "," + w[-3:] + (f"{ax % 1:.2f}"[1:] if frac else "")
        return ("−" if x < 0 and ax else "") + self.cur + n

    def money2(self, x: float) -> str:
        return self.money(x) if abs(x) >= 1 else f"{self.cur}{x:.2f}"

    def rnd(self, x: float) -> float:
        return round(round(x / self.tick) * self.tick + 1e-9, 2)


US = Market("us", ET, 570, DAY_MIN, LAST_ENTRY, SQUARE_OFF, 0.01, "$", "en-US", charges, DEFAULTS, "fees", "US")


from engine import paper_on, save_paper_on


class USPortfolio:
    def __init__(self, logdir: Path, settings: dict, mk: Market = US):
        self.mk = mk
        self.lock = threading.RLock()
        if settings.get("v") != SETTINGS_VERSION:
            settings = {}
        self.P = {**mk.defaults, **{k: v for k, v in settings.items() if k in mk.defaults}}
        self.disabled: set[str] = set(settings.get("disabled", []))
        self.date = dt.datetime.now(mk.tz).date()
        self.db = store.get(logdir.parent / "optrade.db")
        self.book = mk.code
        self.engines: dict[str, USEngine] = {}
        # today's trades and decision log survive a restart: they are read back from the database
        self.trades: list[dict] = self.db.day_trades(self.book, self.date.isoformat())
        self.log: list[dict] = self.db.day_log(self.book, self.date.isoformat())
        self.halt = bool(self.trades) and sum(t.get("net") or 0 for t in self.trades) <= -self.P["dll"]
        self.logroot = logdir
        self.run = paper_on(logdir, self.book)   # the Paper trading switch, remembered across restarts
        self.ended = False
        self.status = "Starting"

    def settings_blob(self) -> dict:
        return {**self.P, "v": SETTINGS_VERSION, "disabled": sorted(self.disabled)}

    def note(self, sym, msg, kind="info", bold="", now=None, data=None):
        now = now or dt.datetime.now(self.mk.tz)
        e = {"t": self.mk.hms(now), "s": sym, "b": bold, "m": msg, "c": kind}
        self.log.insert(0, e)
        del self.log[1500:]
        self.db.add_decision(self.book, self.date.isoformat(), e, data)

    def signal_row(self, r: dict):
        self.db.add_signal(self.book, self.date.isoformat(), {k: r.get(k) for k in SIGNAL_COLS if k in r})

    def open_count(self) -> int:
        return sum(1 for e in self.engines.values() if e.pos)

    def gate(self, sym) -> tuple[str, str] | None:
        P = self.P
        if not self.run:
            return "paper trading is switched off", "paused"
        if sym in self.disabled:
            return "trading is switched off for this stock", "disabled"
        if self.halt:
            return f"daily loss limit of {self.mk.money(P['dll'])} already hit", "loss_limit"
        if len(self.trades) >= P["maxt"]:
            return f"the {P['maxt']}-trade daily cap is reached", "trade_cap"
        if self.open_count() >= P["maxopen"]:
            return f"already holding the maximum of {P['maxopen']} open positions", "max_open"
        return None

    def record(self, t, now):
        t["n"] = len(self.trades) + 1
        self.trades.append(t)
        self.db.add_trade(self.book, self.date.isoformat(), t)
        day = sum(x["net"] for x in self.trades)
        if not self.halt and day <= -self.P["dll"]:
            self.halt = True
            self.note("ALL", f"Daily loss limit hit at {self.mk.money(day)}. No new entries for the rest of the session.", "loss", now=now)

    def heartbeat(self):
        now = dt.datetime.now(self.mk.tz)
        with self.lock:
            for e in self.engines.values():
                e.heartbeat(now)
            if self.mk.minute(now) >= self.mk.day_min and not self.ended and any(e.today for e in self.engines.values()):
                self.ended = True
                net = sum(x["net"] for x in self.trades)
                self.note("ALL", f"Session closed. {len(self.trades)} trades across {len({t['sym'] for t in self.trades})} stocks, net {self.mk.money(net)}.", now=now)

    def set_run(self, run: bool):
        with self.lock:
            self.run = run
            save_paper_on(self.logroot, self.book, run)
            self.note("ALL", "Paper trading switched ON: new entries allowed." if run else
                      "Paper trading switched OFF: no new entries until it is switched back on (kept across restarts); open positions are still managed to their exit.")

    def update_settings(self, s: dict) -> dict:
        with self.lock:
            for k, v in s.items():
                if k in self.mk.defaults:
                    d = self.mk.defaults[k]
                    self.P[k] = bool(v) if isinstance(d, bool) else type(d)(v)
            if "disabled" in s:
                was = self.disabled
                self.disabled = {x for x in s["disabled"] if x in self.engines}
                if set(s) == {"disabled"}:
                    on, off = sorted(was - self.disabled), sorted(self.disabled - was)
                    msg = "; ".join(([f"Trading turned off for {', '.join(off)}"] if off else []) + ([f"Trading turned back on for {', '.join(on)}"] if on else []))
                    self.note("ALL", (msg + (". Open positions are still managed to their exit." if off else ".")) if msg else "Trading list unchanged.")
                    return self.settings_blob()
            P = self.P
            self.note("ALL", f"Settings changed: budget {self.mk.money(P['budget'])} a trade, stop {P['sl']}%, target {P['tgt']}%, trail at +{P['trig']}% with a {P['gap']}% gap, "
                             f"time stop {P['tbars']} min, max {P['maxopen']} open, cap {P['maxt']} trades, loss limit {self.mk.money(P['dll'])}, max spread {P['maxspread']}%, "
                             f"VWAP filter {'on' if P['vwapf'] else 'off'}, RSI filter {'on' if P['rsif'] else 'off'}, shorts {'on' if P['shorts'] else 'off'}"
                             + (f", fractional shares {'on (longs only)' if P['frac'] else 'off'}" if "frac" in P else "") + ".")
            return self.settings_blob()


class USEngine:
    """One stock: 1-minute candles from ticks or polled bars, EMA 9/21, VWAP, RSI 14 and at most one position."""

    def __init__(self, pf: USPortfolio, row: dict):
        self.pf, self.sym, self.name, self.mk = pf, row["sym"], row["name"], pf.mk
        self.key = row.get("key")
        self.ext_vw = None                       # the exchange's own VWAP, when the feed sends one
        self.beta, self.dvol, self.rng = row.get("beta"), row.get("dollar_vol"), row.get("range_pct")
        self.candles: list[dict] = []
        self.cur: dict | None = None
        self.price = self.open = self.prev_close = None
        self.bid = self.ask = None
        self.q_ts: dt.datetime | None = None
        self.last_tick: dt.datetime | None = None
        self.day_vol: int | None = None
        self.cur_vol0: int | None = None
        self.e9 = self.e21 = None
        self.ag = self.al = 0.0
        self.lastc = None
        self.pv = self.vv = 0.0
        self.tw_sum = self.tw_n = 0.0
        self.pos: dict | None = None
        self.cool = 0
        self.ls = 0.0
        self.today = False                       # candles are from today's session (else the previous one, for context)
        self.tracking: list[dict] = []
        self.src = "stream"

    def note(self, msg, kind="info", bold="", now=None, data=None):
        self.pf.note(self.sym, msg, kind, bold, now, data)

    # ---------- indicators ----------
    def _ind(self, c: dict):
        """Advance EMA/RSI with a closed candle (indicators run across days; VWAP is per session)."""
        x = c["c"]
        self.e9 = x if self.e9 is None else x * 0.2 + self.e9 * 0.8
        self.e21 = x if self.e21 is None else x * 2 / 22 + self.e21 * 20 / 22
        ch = x - self.lastc if self.lastc is not None else 0.0
        self.ag = (self.ag * 13 + max(ch, 0)) / 14
        self.al = (self.al * 13 + max(-ch, 0)) / 14
        self.lastc = x
        c["e9"], c["e21"] = self.e9, self.e21
        c["rsi"] = 100 - 100 / (1 + self.ag / (self.al or 1e-9))

    def _vwap(self, c: dict) -> float:
        if c.get("v"):
            self.pv += (c["h"] + c["l"] + c["c"]) / 3 * c["v"]
            self.vv += c["v"]
        self.tw_sum += c["c"]
        self.tw_n += 1
        if self.ext_vw and self.today:
            return self.ext_vw
        return self.pv / self.vv if self.vv else self.tw_sum / self.tw_n

    def _new_session(self):
        self.candles, self.cur, self.today = [], None, True
        self.pv = self.vv = self.tw_sum = self.tw_n = 0.0
        self.open = self.ext_vw = None
        self.cur_vol0 = self.day_vol

    def warmup(self, bars: list[dict], meta: dict):
        """bars: 1-minute bars from the last few sessions. Earlier sessions seed EMA/RSI; the latest is drawn."""
        today = dt.datetime.now(self.mk.tz).date()
        days = sorted({b["d"] for b in bars})
        show = today if today in days else (days[-1] if days else None)
        now_m = self.mk.minute(dt.datetime.now(self.mk.tz))
        for b in bars:
            if b["d"] == today and b["m"] >= now_m:
                continue                         # the minute still forming
            c = {"m": b["m"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]}
            if b["d"] == show:
                c["vw"] = self._vwap(c)
                self._ind(c)
                c["d"] = b["d"]
                self.candles.append(c)
            else:
                self._ind(c)
        self.today = show == today
        if self.candles:
            self.open = self.candles[0]["o"]
            self.price = self.candles[-1]["c"]
        self.prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
        if meta.get("regularMarketPrice"):
            self.price = meta["regularMarketPrice"]

    # ---------- live inputs (under pf.lock) ----------
    def on_quote(self, q: dict, now: dt.datetime):
        """A streamed trade/quote: price, cumulative day volume, maybe bid/ask."""
        px = q.get("price")
        if not px or px <= 0:
            return
        if q.get("market_hours") not in (None, 1):     # pre/post-market prints do not build regular candles
            return
        m = self.mk.minute(now)
        if m < 0 or m >= self.mk.day_min:
            return
        self.price, self.last_tick, self.src = px, now, "stream"
        if q.get("bid") and q.get("ask") and q["ask"] >= q["bid"] > 0:
            self.bid, self.ask, self.q_ts = q["bid"], q["ask"], now
        if not self.today:
            self._new_session()
        if self.open is None:
            self.open = q.get("open") or px
        if q.get("prev_close"):
            self.prev_close = q["prev_close"]
        if q.get("vwap"):
            self.ext_vw = q["vwap"]
        dv = q.get("day_volume")
        if dv:
            self.day_vol = dv
            if self.cur_vol0 is None:
                self.cur_vol0 = dv
        if self.cur is None or m > self.cur["m"]:
            if self.cur:
                self._close_candle()
            self.cur = {"m": m, "o": px, "h": px, "l": px, "c": px, "v": 0}
            self.cur_vol0 = self.day_vol
        else:
            c = self.cur
            c["c"], c["h"], c["l"] = px, max(c["h"], px), min(c["l"], px)
        if self.day_vol and self.cur_vol0 is not None:
            self.cur["v"] = max(0, self.day_vol - self.cur_vol0)
        if self.pos:
            self._manage(now)

    def on_bars(self, bars: list[dict], meta: dict, now: dt.datetime):
        """Polled 1-minute bars (when the stream is quiet): close every finished minute exactly as Yahoo reports it."""
        today = now.astimezone(self.mk.tz).date()
        bars = [b for b in bars if b["d"] == today]
        if not bars:
            return
        if not self.today:
            self._new_session()
        self.src = "poll"
        last_m = self.candles[-1]["m"] if self.candles else -1
        nm = self.mk.minute(now)
        done = [b for b in bars if last_m < b["m"] < nm]
        for b in bars:
            if b["m"] <= last_m:
                continue
            if b["m"] < nm:
                self.cur = None
                self.price = b["c"]
                # catching up after a gap: older minutes only advance the indicators; the newest may trade
                self._push({"m": b["m"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]}, now, signal=b is done[-1])
            else:
                self.cur = {"m": b["m"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]}
        px = meta.get("regularMarketPrice") or bars[-1]["c"]
        self.price, self.last_tick = px, now
        if self.open is None:
            self.open = bars[0]["o"]
        if self.pos:
            self._manage(now)

    def heartbeat(self, now: dt.datetime):
        m = self.mk.minute(now)
        if self.tracking:
            self._track(now, flush=m >= self.mk.day_min)
        if self.cur and m > self.cur["m"] + (1 if self.src == "poll" else 0):   # polled bars are closed by the next poll
            self._close_candle(now)
        if self.pos:
            self._manage(now)
            if m >= self.mk.day_min and self.pos:
                self._exit("Market closed", now)

    def _close_candle(self, now=None):
        c, self.cur = self.cur, None
        self._push(c, now or dt.datetime.now(self.mk.tz))

    def _push(self, c: dict, now: dt.datetime, signal: bool = True):
        c["vw"] = self._vwap(c)
        self._ind(c)
        self.candles.append(c)
        if signal:
            self._signals(now)
        elif self.pos:
            self.pos["bars"] += 1

    # ---------- fills ----------
    def _quote_ok(self, now) -> bool:
        return bool(self.bid and self.ask and self.q_ts and (now - self.q_ts).total_seconds() <= STALE_S)

    def _fill(self, buy: bool, now) -> tuple[float, str]:
        if self._quote_ok(now):
            return (self.ask, "ask") if buy else (self.bid, "bid")
        return self.mk.rnd(self.price * (1 + SLIP if buy else 1 - SLIP)), "last ± 2 bps"

    def _mark(self, now) -> float:
        """Price the open position would close at now."""
        return self._fill(self.pos["side"] == "short", now)[0]

    # ---------- strategy ----------
    def _features(self, c, up, now) -> dict:
        ok = self._quote_ok(now)
        return {"dir": "long" if up else "short", "time": self.mk.hms(now), "minute": c["m"], "price": c["c"], "e9": c["e9"], "e21": c["e21"],
                "ema_gap_pct": (c["e9"] - c["e21"]) / c["c"] * 100, "vwap": c["vw"], "vwap_dist_pct": (c["c"] - c["vw"]) / c["vw"] * 100,
                "rsi": c["rsi"], "candles": len(self.candles), "bid": self.bid if ok else None, "ask": self.ask if ok else None,
                "spread_pct": (self.ask - self.bid) / self.ask * 100 if ok else None, "beta": self.beta, "range_pct": self.rng,
                "quote_age_s": (now - self.q_ts).total_seconds() if self.q_ts else None, "src": self.src}

    def _signals(self, now):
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
            if (q["side"] == "long" and dn) or (q["side"] == "short" and up):
                return self._exit(f"Opposite signal: EMA9 {c['e9']:,.2f} crossed {'below' if dn else 'above'} EMA21 {c['e21']:,.2f}, the trend behind the {q['side']} has flipped", now)
            mk = self._mark(now)
            gain = (mk - q["entry"]) / q["entry"] * (1 if q["side"] == "long" else -1) * 100
            if q["bars"] >= P["tbars"] and gain < 0.1:
                self._exit(f"Time stop: held {q['bars']} min for only {gain:+.2f}%, the move has stalled", now)
            return
        if self.cool > 0:
            self.cool -= 1
        if not (up or dn):
            return
        head = f"{'Bullish' if up else 'Bearish'} cross at {c['c']:,.2f} (EMA9 {c['e9']:,.2f}, EMA21 {c['e21']:,.2f}). Skipped: "
        f = self._features(c, up, now)

        def rej(r, code):
            self.note(head + r, "skip", now=now, data={"code": code, **f})
            self._signal(f, "skip", code, r, now)

        if len(a) < 10:
            return rej("the session has under 10 minutes of candles, too early to trust VWAP", "early")
        if c["m"] + 1 >= self.mk.last_entry:
            return rej(f"after {self.mk.hm(self.mk.last_entry)}, too late in the session for a new scalp", "late")
        if dn and not P["shorts"]:
            return rej("short selling is switched off in the settings", "no_shorts")
        if self.cool > 0:
            return rej(f"cooling off {self.cool} more min after the last exit", "cooldown")
        g = self.pf.gate(self.sym)
        if g:
            return rej(*g)
        if P["vwapf"] and (c["c"] <= c["vw"] if up else c["c"] >= c["vw"]):
            return rej(f"price is {'below' if up else 'above'} VWAP {c['vw']:,.2f}, the cross fights the session's average price", "vwap")
        r = c["rsi"]
        if P["rsif"] and ((r < 50 or r > 72) if up else (r > 50 or r < 28)):
            late = r > 72 if up else r < 28
            return rej(f"RSI {r:.0f} is outside the {'50–72' if up else '28–50'} band ({'stretched, late to chase' if late else 'not enough momentum'})",
                       "rsi_high" if late else "rsi_low")
        if self._quote_ok(now):
            sp = (self.ask - self.bid) / self.ask * 100
            if sp > P["maxspread"]:
                return rej(f"the spread is {self.ask - self.bid:.2f} ({sp:.2f}% of {self.ask:.2f}), wider than the {P['maxspread']}% limit", "spread")
        fill, how = self._fill(up, now)
        if P.get("frac") and up:                       # fractional longs: the whole budget, to 0.0001 share
            qty = math.floor(P["budget"] / fill * 10 ** FRAC_DP) / 10 ** FRAC_DP
            if qty * fill < FRAC_MIN:
                return rej(f"the budget buys under {self.mk.money(FRAC_MIN)} of stock", "budget")
            if float(qty).is_integer():
                qty = int(qty)
        else:                                      # shorts are always whole shares: brokers don't lend fractions
            qty = int(P["budget"] // fill)
        if qty <= 0:
            if dn and P.get("frac"):
                return rej(f"one share costs {self.mk.money(fill)}, above the {self.mk.money(P['budget'])} budget, and fractional shares can't be sold short", "budget")
            return rej(f"one share costs {self.mk.money(fill)}, above the {self.mk.money(P['budget'])} budget per trade", "budget")
        self._enter("long" if up else "short", fill, how, qty, c, now, f)
        self._signal(f, "taken", "taken", "entered", now)

    def _enter(self, side, fill, how, qty, c, now, f):
        P = self.pf.P
        k = 1 if side == "long" else -1
        st, tg = self.mk.rnd(fill * (1 - k * P["sl"] / 100)), self.mk.rnd(fill * (1 + k * P["tgt"] / 100))
        rel = "above" if side == "long" else "below"
        why = (f"EMA9 {c['e9']:,.2f} crossed {rel} EMA21 {c['e21']:,.2f}; price {c['c']:,.2f} is {abs(c['c'] - c['vw']):,.2f} {rel} VWAP {c['vw']:,.2f}; "
               f"RSI {c['rsi']:.0f} confirms momentum. {'Bought' if side == 'long' else 'Sold short'} {fq(qty)} share{'' if qty == 1 else 's'}{' (fractional)' if not float(qty).is_integer() else ''} at {fill:,.2f} ({how}), {self.mk.money(fill * qty)} notional. "
               f"Stop {P['sl']}% at {st:,.2f}, target {P['tgt']}% at {tg:,.2f}, {P['tgt'] / P['sl']:.1f}R.")
        self.pos = {"sym": self.sym, "side": side, "qty": qty, "entry": fill, "stop": st, "tgt": tg, "best": fill, "worst": fill, "trail": False,
                    "bars": 0, "ei": len(self.candles) - 1, "tin": self.mk.hms(now), "t0": now, "ltp": fill, "why": why, "f": f, "settings": self.pf.settings_blob()}
        self.ls = st
        self.note(why, "buy", f"{'BUY' if side == 'long' else 'SHORT'} {fq(qty)} {self.sym} @ {fill:,.2f}.", now,
                  {"code": "entry", "side": side, "qty": qty, "fill": fill, "stop": st, "target": tg, **f})

    def _manage(self, now):
        p, P = self.pos, self.pf.P
        mk = self._mark(now)
        long = p["side"] == "long"
        k = 1 if long else -1
        p["ltp"] = mk
        p["best"] = max(p["best"], mk) if long else min(p["best"], mk)
        p["worst"] = min(p["worst"], mk) if long else max(p["worst"], mk)
        if (p["best"] - p["entry"]) * k >= p["entry"] * P["trig"] / 100:
            ns = self.mk.rnd(p["best"] * (1 - k * P["gap"] / 100))
            if (ns - p["stop"]) * k > 0:
                if not p["trail"]:
                    p["trail"] = True
                    self.note(f"Trail armed: price reached {p['best']:,.2f} ({(p['best'] / p['entry'] - 1) * 100:+.2f}%), stop moved from {p['stop']:,.2f} to {ns:,.2f}"
                              + (", the trade can no longer lose" if (ns - p["entry"]) * k >= 0 else ""), now=now)
                    self.ls = ns
                elif abs(ns - self.ls) / p["entry"] >= 0.002:
                    self.note(f"Trail: stop moved to {ns:,.2f}, {P['gap']}% from the {p['best']:,.2f} extreme", now=now)
                    self.ls = ns
                p["stop"] = ns
        if (mk - p["tgt"]) * k >= 0:
            return self._exit(f"Target hit: {mk:,.2f} reached the {p['tgt']:,.2f} target", now)
        if (mk - p["stop"]) * k <= 0:
            if p["trail"]:
                return self._exit(f"Trailing stop hit at {mk:,.2f}, {abs(1 - mk / p['best']) * 100:.2f}% off the {p['best']:,.2f} extreme"
                                  + (", profit locked" if (mk - p["entry"]) * k >= 0 else ", price gapped through the trail"), now)
            return self._exit(f"Stop loss hit: {mk:,.2f} went through the {p['stop']:,.2f} stop, loss cut as planned", now)
        if self.mk.minute(now) >= self.mk.square_off:
            return self._exit(f"Square-off at {self.mk.hm(self.mk.square_off)}, nothing carried overnight", now)

    def _exit(self, reason, now):
        p = self.pos
        px = self._mark(now)
        k = 1 if p["side"] == "long" else -1
        pts = (px - p["entry"]) * k
        chg = self.mk.charges(p["entry"], px, p["qty"], p["side"])
        code = next((c for w, c in (("Target", "target"), ("Trailing stop", "trail_stop"), ("Stop loss", "stop"), ("Time stop", "time_stop"),
                                    ("Opposite", "opposite"), ("Square-off", "square_off"), ("Market closed", "close")) if reason.startswith(w)), "other")
        best, worst = p["best"], p["worst"]
        t = {"sym": self.sym, "side": p["side"], "qty": p["qty"], "entry": p["entry"], "exit": px, "pts": pts, "chg": chg, "net": pts * p["qty"] - chg,
             "tin": p["tin"], "tout": self.mk.hms(now), "ei": p["ei"], "xi": len(self.candles), "why": p["why"], "out": reason,
             "date": self.pf.date.isoformat(), "ret_pct": pts / p["entry"] * 100, "mins_held": (now - p["t0"]).total_seconds() / 60,
             "bars": p["bars"], "mfe_pct": (best - p["entry"]) * k / p["entry"] * 100, "mae_pct": (worst - p["entry"]) * k / p["entry"] * 100,
             "peak": best, "trough": worst, "trail": p["trail"], "exit_code": code, "f": p.get("f"), "settings": p.get("settings")}
        self.pos = None
        self.cool = 2
        self.pf.record(t, now)
        self.note(f"{reason}. {pts:+,.2f} a share ({t['ret_pct']:+.2f}%), net {self.mk.money(t['net'])} after {self.mk.money2(chg)} {self.mk.fee_word}.",
                  "win" if t["net"] >= 0 else "loss", f"{'SELL' if k == 1 else 'COVER'} {fq(t['qty'])} {self.sym} @ {px:,.2f}.", now,
                  {"code": "exit_" + code, "exit": px, "pts": pts, "net": t["net"], "charges": chg, "mfe_pct": t["mfe_pct"], "mae_pct": t["mae_pct"]})

    # ---------- signal follow-up: the stock price 5, 10 and 15 minutes after every signal ----------
    def _signal(self, f, decision, code, reason, now):
        self.tracking.append({"date": self.pf.date.isoformat(), "sym": self.sym, "decision": decision, "code": code, "reason": reason, **f,
                              "px0": self.price, "t0": now, "k": 1 if f["dir"] == "long" else -1, "hi": self.price, "lo": self.price,
                              "settings": json.dumps(self.pf.settings_blob(), separators=(",", ":"))})

    def _track(self, now, flush=False):
        keep = []
        for r in self.tracking:
            px = self.price
            r["hi"], r["lo"] = max(r["hi"], px), min(r["lo"], px)
            el = (now - r["t0"]).total_seconds() / 60
            for n in (5, 10, 15):
                if el >= n and f"px{n}" not in r:
                    r[f"px{n}"] = px
                    r[f"ret{n}_pct"] = (px / r["px0"] - 1) * 100 * r["k"]
            if el >= 15 or flush:
                fav, adv = (r["hi"], r["lo"]) if r["k"] == 1 else (r["lo"], r["hi"])
                r["best15_pct"] = (fav / r["px0"] - 1) * 100 * r["k"]
                r["worst15_pct"] = (adv / r["px0"] - 1) * 100 * r["k"]
                self.pf.signal_row(r)
            else:
                keep.append(r)
        self.tracking = keep

    # ---------- views ----------
    def summary(self, now) -> dict:
        p = self.pos
        mine = [t for t in self.pf.trades if t["sym"] == self.sym]
        c = self.candles[-1] if self.candles else None
        ref = self.open if self.today else self.prev_close
        return {"sym": self.sym, "name": self.name, "spot": self.price, "open": self.open, "prev": self.prev_close,
                "chg": (self.price / self.prev_close - 1) * 100 if self.price and self.prev_close else ((self.price / ref - 1) * 100 if self.price and ref else None),
                "e9": c and c["e9"], "e21": c and c["e21"], "vw": c and c["vw"], "rsi": c and c["rsi"], "beta": self.beta, "dvol": self.dvol,
                "pos": p and {"side": p["side"], "entry": p["entry"], "ltp": p["ltp"], "qty": p["qty"]},
                "trades": len(mine), "net": sum(t["net"] for t in mine), "on": self.sym not in self.pf.disabled,
                "stale": self.last_tick is None or (now - self.last_tick).total_seconds() > 90}

    def detail(self, now) -> dict:
        return {"sel": self.sym, "name": self.name, "spot": self.price, "open": self.open, "prev": self.prev_close, "candles": self.candles, "cur": self.cur,
                "pos": self.pos and {k: v for k, v in self.pos.items() if k not in ("t0",)}, "cool": self.cool, "today": self.today,
                "bid": self.bid, "ask": self.ask, "beta": self.beta, "dvol": self.dvol, "rng": self.rng, "src": self.src,
                "stale": self.last_tick is None or (now - self.last_tick).total_seconds() > 30}


class USApp:
    """Boots the US session (universe, warm-up, stream), keeps it fed, and rebuilds it every New York morning."""

    def __init__(self, data: Path, n: int = 30):
        self.data, self.n = data, n
        self.logdir = data / "logs-us"
        self.settings_path = data / "settings_us.json"
        self.pf: USPortfolio | None = None
        self.y = Yahoo()
        self.stream: Stream | None = None
        self.status = "Starting"
        self.mode = "stream"
        self.booted_for = None
        self.history = True
        self.refused_until = 0.0

    def set_status(self, s):
        self.status = s
        if self.pf:
            self.pf.status = s
        log.info("US: %s", s)

    def start(self):
        threading.Thread(target=self._boot_loop, daemon=True, name="us-boot").start()
        threading.Thread(target=self._heartbeat, daemon=True, name="us-heartbeat").start()
        threading.Thread(target=self._poller, daemon=True, name="us-poll").start()

    def _boot_loop(self):
        while True:
            try:
                self._boot()
                return
            except Exception as e:
                self.set_status(f"Error: {e}. Retrying in 60s")
                log.exception("US boot failed")
                time.sleep(60)

    def _boot(self):
        self.booted_for = dt.datetime.now(ET).date()
        rows = rank(self.y, self.n, self.data / "us_universe.json", self.set_status)
        if not rows:
            raise RuntimeError("Yahoo returned no usable daily data for the US universe")
        settings = {}
        try:
            settings = json.loads(self.settings_path.read_text())
        except (OSError, ValueError):
            pass
        pf = USPortfolio(self.logdir, settings)
        refused = 0
        for i, r in enumerate(rows):
            e = USEngine(pf, r)
            pf.engines[r["sym"]] = e
            if refused >= 2:
                continue                                       # Yahoo is refusing: don't keep asking
            self.set_status(f"Loading recent 1-minute candles ({i + 1}/{len(rows)}: {r['sym']})")
            try:
                bars, meta = self.y.minute_bars(r["sym"], "5d")
                e.warmup(bars, meta)
                refused = 0
            except Refused as ex:
                refused += 1
                log.warning("US history %s: %s", r["sym"], ex)
            except Exception as ex:
                log.warning("US history %s: %s", r["sym"], ex)
        self.history = refused < 2
        fixed = any(r.get("fixed") for r in rows)
        pf.note("ALL", f"Paper trading {len(rows)} US stocks, "
                       + ("a fixed list of liquid names (Yahoo refused the daily data used for ranking)" if fixed else
                          f"the {len(rows)} with the most 20-day dollar volume out of {len(UNIVERSE)} large, heavily traded US stocks")
                       + f": {', '.join(r['sym'] for r in rows)}. "
                       + ("" if self.history else "Yahoo also refused recent 1-minute history, so indicators warm up from live prices (about 21 minutes). ")
                       + "Rules: on a bullish EMA 9/21 cross go long, on a bearish one go short, "
                       "only when price agrees with VWAP and RSI shows momentum. Prices from Yahoo Finance; fills at the streamed bid/ask when known, "
                       "otherwise last price ± 2 bps. No order is sent anywhere.")
        if self.stream:
            self.stream.close()
        self.pf = pf
        self.stream = Stream(list(pf.engines), self.on_quote, self.set_status)
        self.stream.start()
        self.set_status("Connecting to the Yahoo price stream" if market_state() == "open" else "Ready. US market closed, waiting for 09:30 New York time")

    def on_quote(self, q):
        pf = self.pf
        if not pf:
            return
        e = pf.engines.get(q["id"])
        if not e:
            return
        with pf.lock:
            e.on_quote(q, dt.datetime.now(ET))

    def _stream_healthy(self) -> bool:
        s = self.stream
        return bool(s and s.connected and time.time() - s.last_msg < 45)

    def _poller(self):
        """When the stream is down or silent in market hours, poll 1-minute bars round-robin (about one stock every 0.4s)."""
        i = 0
        while True:
            time.sleep(0.5)
            pf = self.pf
            if not pf or market_state() != "open" or self._stream_healthy():
                if pf and self.mode != "stream" and self._stream_healthy():
                    self.mode = "stream"
                    self.set_status("Live: Yahoo price stream")
                continue
            if self.mode != "poll":
                self.mode = "poll"
                self.set_status("Live: polling Yahoo 1-minute bars (the price stream is quiet)")
            syms = list(pf.engines)
            sym = syms[i % len(syms)]
            i += 1
            if time.time() < self.refused_until:
                continue
            try:
                bars, meta = self.y.minute_bars(sym, "1d")
            except Refused as ex:
                self.refused_until = time.time() + 300
                self.set_status(f"Waiting: the price stream is quiet and {ex}. Trying again in 5 minutes")
                continue
            except Exception as ex:
                log.warning("US poll %s: %s", sym, ex)
                continue
            with pf.lock:
                if self.pf is pf:
                    pf.engines[sym].on_bars(bars, meta, dt.datetime.now(ET))

    def _heartbeat(self):
        while True:
            time.sleep(1)
            pf = self.pf
            try:
                now = dt.datetime.now(ET)
                if pf:
                    pf.heartbeat()
                    if market_state(now) == "open" and self._stream_healthy() and not pf.status.startswith("Live"):
                        self.mode = "stream"
                        self.set_status("Live: Yahoo price stream")
                if (self.booted_for and now.date() != self.booted_for and now.weekday() < 5 and now.time() >= dt.time(9, 0)
                        and not (pf and pf.open_count())):
                    self.pf = None                                     # new New York trading day: re-rank and warm up again
                    threading.Thread(target=self._boot_loop, daemon=True, name="us-boot").start()
                    self.booted_for = now.date()
            except Exception:
                log.exception("US heartbeat")

    def state(self, sel: str = "") -> dict:
        now = dt.datetime.now(ET)
        ms = market_state(now)
        base = {"live": True, "clock": hms(now), "market": ms, "marketOpen": ms == "open", "nextIn": 60 - now.second, "mode": self.mode,
                "ist": now.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%H:%M")}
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
