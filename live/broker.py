"""Real orders on Upstox, mirroring the options scalper's paper trades on Nifty and stock options.

The paper engine decides; this module copies its entries and exits to the broker, one lot and one position at a time,
within hard limits. It is off until switched on from the dashboard, and the switch persists across restarts.

Safety rules:
- Entries are marketable LIMIT buys (ask + a small buffer). Unfilled after a few seconds: cancelled, no chase.
- Every filled entry gets a protective SELL stop-loss order at the broker straight away, so a crash, restart or lost
  connection still leaves the position protected. If that order cannot be placed, the position is closed at once.
- Trail moves modify that stop order. Exits cancel it first, then sell with repriced LIMIT orders until filled.
- A sell is never larger than the net quantity Upstox reports as held for that contract: no accidental short.
- Limits: 1 lot, 1 open position, 5 real trades a day, and real trading halts for the day after a 500 rupee loss.
- An open real position left over from before a restart is closed when the app comes back.
- All broker calls run on one worker thread, so the price feed is never blocked by HTTP.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import queue
import threading
import time
from pathlib import Path

import requests

from engine import IST, LAST_ENTRY, SQUARE_OFF, charges, inr, minute_of, r05

log = logging.getLogger("optrade.real")

ORDER_API = os.getenv("UPSTOX_ORDER_API", "https://api-hft.upstox.com")   # place / modify / cancel
READ_API = os.getenv("UPSTOX_READ_API", "https://api.upstox.com")          # order details, positions
TAG = "optrade"

LIMITS = {"syms": ["NIFTY"], "stocks": True, "indices": True, "lots": 1, "maxopen": 1, "maxt": 5, "dll": 500.0, "max_cost": 15000.0}
FILL_WAIT = 8.0          # seconds an entry may rest before it is cancelled
EXIT_STEPS = (0.01, 0.03, 0.06, 0.10, 0.15)   # exit limit: bid minus this fraction, repriced every few seconds
SL_LIMIT_GAP = 0.05      # protective stop: limit price this fraction under the trigger


# what the dashboard may change, with the allowed range; "maxopen" stays 1 (one tracked position)
EDITABLE = {"lots": (int, 1, 10), "maxt": (int, 1, 50), "dll": (float, 100.0, 100000.0), "max_cost": (float, 1000.0, 1000000.0), "stocks": (bool, None, None), "indices": (bool, None, None)}


def eligible(sym: str, kind: str | None) -> bool:
    """Which paper trades are copied to the broker: Nifty always; F&O stock options and the other indices (BankNifty, Sensex) if switched on."""
    return sym in LIMITS["syms"] or (LIMITS["stocks"] and kind == "stock") or (LIMITS.get("indices") and kind == "index")


def scope_text() -> str:
    parts = ["Nifty"] + (["BankNifty", "Sensex"] if LIMITS.get("indices") else []) + (["stock"] if LIMITS["stocks"] else [])
    return (", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]) + " options"


class BrokerError(Exception):
    pass


class Upstox:
    """The handful of Upstox order endpoints this app uses."""

    def __init__(self, token: str):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"})

    def _do(self, method: str, url: str, **kw) -> dict:
        try:
            r = self.s.request(method, url, timeout=10, **kw)
        except requests.RequestException as e:
            raise BrokerError(f"network: {e}") from e
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code >= 400 or j.get("status") == "error":
            errs = j.get("errors") or []
            msg = "; ".join(f"{e.get('message') or e.get('errorCode')}" for e in errs) or r.text[:200]
            raise BrokerError(f"HTTP {r.status_code}: {msg}")
        return j

    def place(self, key: str, side: str, qty: int, order_type: str, price: float = 0.0, trigger: float = 0.0) -> str:
        j = self._do("POST", f"{ORDER_API}/v3/order/place", json={
            "quantity": qty, "product": "I", "validity": "DAY", "price": round(price, 2), "tag": TAG, "instrument_token": key,
            "order_type": order_type, "transaction_type": side, "disclosed_quantity": 0, "trigger_price": round(trigger, 2),
            "is_amo": False, "slice": False})
        d = j.get("data") or {}
        oid = (d.get("order_ids") or [None])[0] or d.get("order_id")
        if not oid:
            raise BrokerError(f"no order id in reply: {str(j)[:200]}")
        return str(oid)

    def modify(self, oid: str, qty: int, order_type: str, price: float, trigger: float = 0.0):
        self._do("PUT", f"{ORDER_API}/v3/order/modify", json={
            "order_id": oid, "quantity": qty, "validity": "DAY", "price": round(price, 2), "order_type": order_type,
            "disclosed_quantity": 0, "trigger_price": round(trigger, 2)})

    def cancel(self, oid: str):
        self._do("DELETE", f"{ORDER_API}/v3/order/cancel", params={"order_id": oid})

    def details(self, oid: str) -> dict:
        return self._do("GET", f"{READ_API}/v2/order/details", params={"order_id": oid}).get("data") or {}

    def ltp(self, key: str) -> float | None:
        d = self._do("GET", f"{READ_API}/v2/market-quote/ltp", params={"instrument_key": key}).get("data") or {}
        for v in d.values():
            if v.get("last_price"):
                return float(v["last_price"])
        return None

    def held(self, key: str) -> int:
        """Net quantity of this contract held today, from Upstox's own position book."""
        for p in self._do("GET", f"{READ_API}/v2/portfolio/short-term-positions").get("data") or []:
            if p.get("instrument_token") == key:
                return int(p.get("quantity") or 0)
        return 0


def _status(d: dict) -> str:
    return (d.get("status") or "").lower()


class RealTrader:
    def __init__(self, data: Path, store, notify=None):
        self.path = data / "real.json"
        self.db = store
        self.notify = notify or (lambda *a, **k: None)     # (msg, kind, bold) into the options decision log
        self.lock = threading.RLock()
        self.q: queue.Queue = queue.Queue()
        self.api: Upstox | None = None
        self.quote = lambda key: None                       # latest {bid, ask, ltp} for a contract, set by the server
        st = self._load()
        for k, v in (st.get("limits") or {}).items():          # limits changed on the dashboard earlier
            if k in EDITABLE:
                LIMITS[k] = self._clean(k, v)
        self.on = bool(st.get("on"))
        self.pos: dict | None = st.get("pos")              # the open real position, persisted so a restart can close it
        self.date = dt.datetime.now(IST).date().isoformat()
        self.trades: list[dict] = self.db.day_trades("real", self.date)
        self.sigs: list[dict] = self._sigs_from_db()          # today's Nifty crosses: what paper did, what the broker got
        self.job: dict | None = None                          # the entry being worked, shared with its signal row
        self._skip_why: str | None = None
        self.busy = False
        self.working = False                               # the worker is in the middle of a broker job
        self.pending_key = None                            # contract of an entry still being worked
        self.last = ""                                      # last thing that happened, for the dashboard
        self.errors: list[dict] = []
        threading.Thread(target=self._worker, daemon=True, name="real-orders").start()

    # ---------- state ----------
    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"on": self.on, "pos": self.pos, "limits": {k: LIMITS[k] for k in EDITABLE}}, default=str))
        tmp.replace(self.path)

    def _roll_day(self):
        d = dt.datetime.now(IST).date().isoformat()
        if d != self.date:
            self.date, self.trades, self.errors, self.sigs = d, [], [], []

    def _sigs_from_db(self) -> list[dict]:
        """After a restart: today's eligible crosses from the log database (the broker side of them is not known)."""
        out = []
        for r in self.db.day_signals("opt", self.date):
            if not eligible(r.get("sym") or "", r.get("kind")):
                continue
            out.append({"t": str(r.get("time") or "")[:8], "sym": r.get("sym"), "dir": r.get("dir"), "paper": r.get("decision"), "code": r.get("code"),
                        "why": r.get("reason"), "real": "not known (before the last restart)"})
        return out

    def on_signal(self, sym: str, decision: str, code: str, reason: str, now: dt.datetime, direction: str | None, kind: str | None = None):
        """Every EMA cross on an eligible underlying, taken or skipped by the paper strategy."""
        if not eligible(sym, kind):
            return
        with self.lock:
            self._roll_day()
            row = {"t": f"{now:%H:%M:%S}", "sym": sym, "dir": direction, "paper": decision, "code": code, "why": reason}
            if decision == "taken" and self.job is not None:
                row["job"] = self.job
                self.job = None
            elif decision == "taken":
                row["real"] = self._skip_why or "not sent"
            else:
                row["real"] = "not sent: the paper strategy skipped this cross"
            self.sigs.append(row)
            del self.sigs[:-300]

    def day_net(self) -> float:
        return sum(t.get("net") or 0 for t in self.trades)

    def halted(self) -> bool:
        return self.day_net() <= -LIMITS["dll"]

    def _say(self, msg: str, kind: str = "info", bold: str = ""):
        self.last = f"{dt.datetime.now(IST):%H:%M:%S} {bold} {msg}".strip()
        log.info("REAL %s %s", bold, msg)
        try:
            self.notify(msg, kind, bold)
        except Exception:
            log.exception("notify")

    def _err(self, what: str, e: Exception):
        self.errors.insert(0, {"t": f"{dt.datetime.now(IST):%H:%M:%S}", "m": f"{what}: {e}"})
        del self.errors[20:]
        self._say(f"{what} failed: {e}", "loss", "REAL ORDER PROBLEM.")

    def state(self) -> dict:
        with self.lock:
            self._roll_day()
            return {"on": self.on, "connected": self.api is not None, "pos": self.pos, "trades": self.trades,
                    "net": round(self.day_net(), 2), "halted": self.halted(), "busy": self.busy or self.working, "last": self.last,
                    "errors": self.errors[:5], "limits": dict(LIMITS),
                    "signals": [{**{k: v for k, v in r.items() if k != "job"}, "real": (r.get("job") or {}).get("real") or r.get("real")}
                                for r in reversed(self.sigs[-100:])]}

    # ---------- wiring ----------
    def connect(self, token: str):
        """Called after each daily Upstox login. Closes anything left open by an earlier run."""
        with self.lock:
            self.api = Upstox(token)
            if self.pos:
                self._say(f"A real position from before the restart is still recorded: {self.pos['qty']} {self.pos['name']}. Closing it now.",
                          "info", "REAL: CLEAN-UP.")
                self.q.put(("exit", "Closed after a restart: the paper trade it mirrored was lost"))

    @staticmethod
    def _clean(k: str, v):
        typ, lo, hi = EDITABLE[k]
        if typ is bool:
            return bool(v)
        v = typ(v)
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be between {lo:g} and {hi:g}")
        return v

    def set_limits(self, d: dict) -> dict:
        """Change the real-order limits from the dashboard. Applies to the next entry; an open position is not touched."""
        with self.lock:
            new = {k: self._clean(k, v) for k, v in d.items() if k in EDITABLE}
            if not new or all(LIMITS[k] == v for k, v in new.items()):
                return self.state()
            LIMITS.update(new)
            self._save()
            self._say(f"Real-order limits changed: {scope_text()}, {LIMITS['lots']} lot{'s' if LIMITS['lots'] > 1 else ''} a trade, "
                      f"at most {inr(LIMITS['max_cost'])} a trade, {LIMITS['maxt']} trades a day, stop for the day after a {inr(LIMITS['dll'])} loss.",
                      "info", "REAL LIMITS.")
            return self.state()

    def set_on(self, on: bool) -> dict:
        with self.lock:
            if on == self.on:
                return self.state()
            self.on = on
            self._save()
            if on:
                self._say(f"Real orders switched ON: {scope_text()}, {LIMITS['lots']} lot{'s' if LIMITS['lots'] > 1 else ''}, {LIMITS['maxopen']} position at a time, at most {LIMITS['maxt']} trades "
                          f"a day, stops for the day after a {inr(LIMITS['dll'])} loss. Paper trading carries on beside it.", "info", "REAL ORDERS ON.")
            else:
                self._say("Real orders switched OFF. No new real entries" + ("; the open real position is being closed." if self.pos else "."), "info", "REAL ORDERS OFF.")
                if self.pos:
                    self.q.put(("exit", "Real orders switched off from the dashboard"))
            return self.state()

    # ---------- hooks from the paper engine (called under the portfolio lock: never block) ----------
    def gate(self, sym: str, now: dt.datetime, kind: str | None = None) -> str | None:
        self._roll_day()
        if not self.on:
            return "off"
        if self.api is None:
            return "not logged in to Upstox"
        if not eligible(sym, kind):
            return "not a real-traded underlying"
        if self.pos or self.busy or self.working or not self.q.empty():
            return f"already holding {LIMITS['maxopen']} real position"
        if len(self.trades) >= LIMITS["maxt"]:
            return f"the {LIMITS['maxt']}-trade real daily cap is reached"
        if self.halted():
            return f"real daily loss limit of {inr(LIMITS['dll'])} hit"
        if minute_of(now) >= LAST_ENTRY:
            return "too late in the session"
        return None

    def on_entry(self, e, p: dict, now: dt.datetime):
        with self.lock:
            self.job, self._skip_why = None, None
            why = self.gate(e.sym, now, e.kind)
            if why and eligible(e.sym, e.kind):
                self._skip_why = "not sent: " + ("real orders are switched off" if why == "off" else why)
            if why:
                if why not in ("off", "not a real-traded underlying"):
                    self._say(f"Paper entry {e.sym} {p['k']:g} {p['type']} not copied to the broker: {why}.", "skip", "REAL: SKIPPED.")
                return
            qty = LIMITS["lots"] * e.lot
            cost = p["entry"] * qty
            if cost > LIMITS["max_cost"]:
                what = f"{LIMITS['lots']} lots" if LIMITS["lots"] > 1 else "one lot"
                self._say(f"Paper entry not copied: {what} cost {inr(cost)}, above the {inr(LIMITS['max_cost'])} real cap per trade.", "skip", "REAL: SKIPPED.")
                self._skip_why = f"not sent: {what} cost {inr(cost)}, above the {inr(LIMITS['max_cost'])} real cap per trade"
                return
            self.busy = True
            self.pending_key = p["key"]
            self.job = {"real": "sending a limit buy to Upstox…"}
            self.q.put(("entry", {"job": self.job, "key": p["key"], "sym": e.sym, "k": p["k"], "type": p["type"], "qty": qty, "lot": e.lot,
                                  "name": f"{e.sym} {p['k']:g} {p['type']}", "stop": p["stop"], "paper_entry": p["entry"],
                                  "expiry": e.expiry, "bse": e.bse, "tin": p["tin"]}))

    def on_stop(self, e, p: dict):
        with self.lock:
            if self.pos and self.pos["key"] == p["key"] and p["stop"] >= self.pos.get("sl_trigger", 0) + 0.05:
                self.q.put(("trail", p["stop"]))

    def on_exit(self, e, p: dict, reason: str):
        with self.lock:
            if (self.pos and self.pos["key"] == p["key"]) or (self.busy and self.pending_key == p["key"]):
                self.q.put(("exit", reason))

    # ---------- worker ----------
    def _worker(self):
        while True:
            try:
                job, arg = self.q.get(timeout=2)
            except queue.Empty:
                job, arg = "tick", None
            self.working = job != "tick"
            try:
                if job == "entry":
                    self._entry(arg)
                elif job == "trail":
                    self._trail(arg)
                elif job == "exit":
                    self._exit(arg)
                else:
                    self._tick()
            except Exception as e:                       # never let the worker die
                log.exception("real worker")
                self._err(job, e)
            finally:
                self.working = False
                if job == "entry":
                    with self.lock:
                        self.busy = False
                        self.pending_key = None

    def _px(self, key: str, side: str) -> float | None:
        q = self.quote(key) or {}
        v = q.get(side) or q.get("ltp")
        if not v and self.api:                       # not on the live feed (e.g. after a restart): ask the broker
            try:
                v = self.api.ltp(key)
            except BrokerError:
                v = None
        return float(v) if v else None

    def _wait(self, oid: str, secs: float) -> dict:
        end = time.time() + secs
        d = {}
        while time.time() < end:
            d = self.api.details(oid)
            if _status(d) in ("complete", "rejected", "cancelled"):
                return d
            time.sleep(0.5)
        return d

    def _entry(self, a: dict):
        if self.pos:
            return
        job = a.get("job") or {}
        ask = self._px(a["key"], "ask")
        if not ask:
            job["real"] = "not sent: no live ask price for the contract"
            return self._say(f"No live ask for {a['name']}; real entry skipped.", "skip", "REAL: SKIPPED.")
        price = r05(ask + max(0.10, ask * 0.01))
        try:
            oid = self.api.place(a["key"], "BUY", a["qty"], "LIMIT", price)
        except BrokerError as e:
            job["real"] = f"Upstox refused the buy: {e}"
            return self._err(f"Buy {a['name']}", e)
        job["real"] = f"buy order {oid} sent at up to {price:.2f}, waiting for a fill"
        d = self._wait(oid, FILL_WAIT)
        if _status(d) != "complete":
            if _status(d) not in ("rejected", "cancelled"):
                try:
                    self.api.cancel(oid)
                except BrokerError:
                    pass
                d = self._wait(oid, 3)
        filled = int(d.get("filled_quantity") or (a["qty"] if _status(d) == "complete" else 0))
        if filled <= 0:
            msg = d.get("status_message") or _status(d) or "not filled"
            job["real"] = f"buy order {oid} not filled within {FILL_WAIT:.0f}s at up to {price:.2f} ({msg}), cancelled"
            return self._say(f"Buy {a['qty']} {a['name']} at up to {price:.2f} was not filled ({msg}); no real position.", "skip", "REAL: NO FILL.")
        avg = float(d.get("average_price") or price)
        job["real"] = f"BOUGHT {filled} at {avg:.2f} (order {oid})"
        with self.lock:
            self.pos = {**a, "qty": filled, "entry": avg, "buy_oid": oid, "t0": dt.datetime.now(IST).isoformat(),
                        "tin": f"{dt.datetime.now(IST):%H:%M:%S}"}
            self._save()
        self._say(f"Bought {filled} {a['name']} at {avg:.2f} (paper {a['paper_entry']:.2f}, slippage {avg - a['paper_entry']:+.2f}). Order {oid}.",
                  "buy", "REAL BUY.")
        self._protect(a["stop"])

    def _protect(self, trigger: float):
        """Place the broker-side stop-loss. Without it the position is not allowed to stay open."""
        p = self.pos
        bid = self._px(p["key"], "bid") or p["entry"]
        trigger = min(r05(trigger), r05(bid - 0.10))
        price = r05(max(0.05, trigger * (1 - SL_LIMIT_GAP)))
        try:
            p["sl_oid"] = self.api.place(p["key"], "SELL", p["qty"], "SL", price, trigger)
            p["sl_trigger"] = trigger
            with self.lock:
                self._save()
            self._say(f"Protective stop placed at the broker: sell {p['qty']} if the premium trades at {trigger:.2f} (limit {price:.2f}).", "info", "REAL STOP.")
        except BrokerError as e:
            self._err("Protective stop", e)
            self._exit("Closed at once: the broker would not take the protective stop order")

    def _trail(self, trigger: float):
        p = self.pos
        if not p or not p.get("sl_oid") or trigger < p.get("sl_trigger", 0) + 0.05:
            return
        bid = self._px(p["key"], "bid")
        trigger = r05(min(trigger, (bid or trigger + 1) - 0.10))
        if trigger < p.get("sl_trigger", 0) + 0.05:
            return
        price = r05(max(0.05, trigger * (1 - SL_LIMIT_GAP)))
        try:
            self.api.modify(p["sl_oid"], p["qty"], "SL", price, trigger)
            p["sl_trigger"] = trigger
            with self.lock:
                self._save()
            self._say(f"Broker stop raised to {trigger:.2f}.", "info", "REAL TRAIL.")
        except BrokerError as e:
            d = self._safe_details(p["sl_oid"])
            if _status(d) == "complete":
                return self._closed(float(d.get("average_price") or trigger), "Broker stop-loss filled", p["sl_oid"])
            self._err("Raise broker stop", e)

    def _safe_details(self, oid: str) -> dict:
        try:
            return self.api.details(oid)
        except BrokerError:
            return {}

    def _exit(self, reason: str):
        p = self.pos
        if not p:
            return
        if p.get("sl_oid"):                                # the broker stop may already have sold it
            d = self._safe_details(p["sl_oid"])
            if _status(d) == "complete":
                return self._closed(float(d.get("average_price") or p.get("sl_trigger") or 0), "Broker stop-loss filled", p["sl_oid"])
            if _status(d) not in ("cancelled", "rejected"):
                try:
                    self.api.cancel(p["sl_oid"])
                except BrokerError as e:
                    log.warning("cancel stop: %s", e)
                d = self._wait(p["sl_oid"], 3)
                if _status(d) == "complete":
                    return self._closed(float(d.get("average_price") or p.get("sl_trigger") or 0), "Broker stop-loss filled", p["sl_oid"])
        try:
            held = self.api.held(p["key"])
        except BrokerError as e:
            self._err("Read positions before selling", e)
            time.sleep(3)
            return self.q.put(("exit", reason))           # try again; never sell blind
        qty = min(p["qty"], held)
        if qty <= 0:
            return self._closed(p.get("sl_trigger") or p["entry"], f"{reason}; Upstox shows nothing left to sell", None, unknown=True)
        oid, d = None, {}
        for step in EXIT_STEPS:
            bid = self._px(p["key"], "bid") or p["entry"]
            price = r05(max(0.05, bid * (1 - step)))
            try:
                if oid is None:
                    oid = self.api.place(p["key"], "SELL", qty, "LIMIT", price)
                else:
                    self.api.modify(oid, qty, "LIMIT", price)
            except BrokerError as e:
                d = self._safe_details(oid) if oid else {}
                if _status(d) == "complete":
                    break
                self._err(f"Sell {p['name']}", e)
                if oid is None:
                    time.sleep(2)
                    continue
            d = self._wait(oid, 4)
            if _status(d) == "complete":
                break
            if _status(d) in ("rejected", "cancelled"):
                oid = None
        if _status(d) != "complete":
            self._say(f"Sell {qty} {p['name']} is NOT filled yet. Retrying; check the position in Upstox.", "loss", "REAL EXIT PENDING.")
            time.sleep(3)
            return self.q.put(("exit", reason))
        self._closed(float(d.get("average_price") or price), reason, oid)

    def _closed(self, px: float, reason: str, oid: str | None, unknown: bool = False):
        p = self.pos
        qty = p["qty"]
        pts = px - p["entry"]
        chg = charges(p["entry"], px, qty, p.get("bse", False))
        t = {"n": len(self.trades) + 1, "date": self.date, "sym": p["sym"], "k": p["k"], "type": p["type"], "key": p["key"], "expiry": p.get("expiry"),
             "qty": qty, "entry": p["entry"], "exit": px, "pts": pts, "chg": chg, "net": pts * qty - chg, "tin": p.get("tin"),
             "tout": f"{dt.datetime.now(IST):%H:%M:%S}", "out": reason, "buy_oid": p.get("buy_oid"), "sell_oid": oid,
             "paper_entry": p.get("paper_entry"), "price_unknown": unknown}
        with self.lock:
            self.trades.append(t)
            self.db.add_trade("real", self.date, t)
            self.pos = None
            self._save()
        self._say(f"{reason}. Sold {qty} {p['name']} at {px:.2f}{' (price not confirmed by the broker)' if unknown else ''}: "
                  f"{pts:+.2f} a unit, net {inr(t['net'])} after about {inr(chg)} charges. Real P&L today {inr(self.day_net())}.",
                  "win" if t["net"] >= 0 else "loss", "REAL SELL.")
        if self.halted():
            self._say(f"Real daily loss limit of {inr(LIMITS['dll'])} reached. No more real entries today; paper trading continues.", "loss", "REAL HALT.")

    def _tick(self):
        """Backstop: nothing real stays open past the square-off, whatever the paper engine is doing."""
        if self.pos and self.api and minute_of(dt.datetime.now(IST)) >= SQUARE_OFF + 1:
            self._exit("Square-off backstop at 15:16")

    def checks(self, pf, now: dt.datetime) -> list[dict]:
        """Everything that has to be true for the next signal to become a real order: ok True / False, or None for info."""
        out = []

        def add(ok, label, detail=""):
            out.append({"ok": ok, "label": label, "detail": detail})
        st = self.state()
        m = minute_of(now)
        add(st["on"], "Real orders switched on", "" if st["on"] else "Turn them on above.")
        add(st["connected"], "Logged in to Upstox today", "" if st["connected"] else "Press 'Log in with Upstox' on the dashboard.")
        add(now.weekday() < 5 and 0 <= m < LAST_ENTRY, "Within entry hours (09:15–15:00, weekdays)",
            f"Now {now:%a %H:%M}." if not (now.weekday() < 5 and 0 <= m < LAST_ENTRY) else "")
        add(not st["pos"] and not st["busy"], "No real position or order in progress",
            f"Holding {st['pos']['qty']} {st['pos']['name']}." if st["pos"] else "Working an order." if st["busy"] else "")
        add(len(st["trades"]) < LIMITS["maxt"], f"Real trades today below {LIMITS['maxt']}", f"{len(st['trades'])} of {LIMITS['maxt']} used.")
        add(not st["halted"], f"Real P&L today above −{inr(LIMITS['dll'])}", f"Now {inr(st['net'])}.")
        if pf is None:
            add(False, "Paper trading running", "Waiting for the Upstox login and today's data.")
            return out
        P = pf.P
        add(pf.run, "Paper trading switched on", "" if pf.run else "Real orders copy paper entries: switch Paper trading on in the header.")
        add(not pf.halt, "Paper daily loss limit not hit", "" if not pf.halt else f"Paper lost {inr(P['dll'])} today; no paper entries, so nothing to copy.")
        add(len(pf.trades) < P["maxt"], f"Paper trade cap not reached ({len(pf.trades)} of {P['maxt']})",
            "" if len(pf.trades) < P["maxt"] else "Raise 'Max trades a day' in Strategy settings.")
        e = pf.engines.get(LIMITS["syms"][0])
        el = [x for x in pf.engines.values() if eligible(x.sym, x.kind)]
        on = [x for x in el if x.sym not in pf.disabled]
        add(bool(on), f"Real-traded underlyings ticked 'Trade' in the watchlist ({len(on)} of {len(el)})",
            ("Nifty is unticked. " if e is not None and e.sym in pf.disabled else "")
            + ("Tick them in the Watchlist tab." if not on else ("Only these can send real orders." if LIMITS.get("indices") else "Only these can send real orders; BankNifty and Sensex stay paper.")))
        opn = [x.sym for x in pf.engines.values() if x.pos]
        free = pf.open_count() < P["maxopen"]
        add(free, f"A free paper slot (Max open positions {P['maxopen']}, {len(opn)} in use)",
            "" if free else f"Paper is holding {', '.join(opn)}; every new cross is skipped until a slot frees up. "
                            "Raise 'Max open positions' in Settings to let more crosses through.")
        if e is None:
            return out
        age = (now - e.last_tick).total_seconds() if e.last_tick else None
        add(age is not None and age < 15, "Nifty prices streaming (stocks stream the same way)", f"Last tick {age:.0f}s ago." if age is not None else "No Nifty tick yet.")
        add(len(e.candles) >= 22, "Indicators warmed up (22 one-minute candles)", f"{len(e.candles)} candles so far.")
        if e.candles:
            c = e.candles[-1]
            bull = c["e9"] > c["e21"]
            nxt = "bearish cross → buy PE" if bull else "bullish cross → buy CE"
            vw_ok = (c["c"] < c["vw"]) if bull else (c["c"] > c["vw"])
            rsi_ok = (28 <= c["rsi"] <= 50) if bull else (50 <= c["rsi"] <= 72)
            add(None, f"Waiting for: a cross on any of {len(on)} underlyings; for Nifty, a {nxt}",
                f"EMA9 {c['e9']:,.2f} is {'above' if bull else 'below'} EMA21 {c['e21']:,.2f} by {abs(c['e9'] - c['e21']):,.2f}. "
                f"If that cross came now, the VWAP filter would {'pass' if vw_ok or not P['vwapf'] else 'block it'} "
                f"(price {c['c']:,.2f} vs VWAP {c['vw']:,.2f}) and the RSI filter would {'pass' if rsi_ok or not P['rsif'] else 'block it'} "
                f"(RSI {c['rsi']:.0f}, needs {'28–50' if bull else '50–72'}).")
        return out

