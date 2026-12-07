"""Run:  python server.py   then open http://localhost:8000

Logs in to Upstox with TOTP, streams live Nifty, futures and ATM option quotes,
and paper-trades the scalping strategy. No orders are ever placed.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from engine import DAY_MIN, IST, Engine, minute_of
from upstox import INDEX_KEY, Feed, Rest, get_token, nifty_contracts, parse, to_minute_candles

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
SETTINGS = HERE / "settings.json"
LOGDIR = HERE / "logs"
load_dotenv(ENV)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scalper")


class App:
    def __init__(self):
        self.engine: Engine | None = None
        self.feed: Feed | None = None
        self.status = "Starting"
        self.error = ""
        self.fut_key = None
        self.opt_keys: dict[str, tuple] = {}
        self.subscribed_atm = None

    def set_status(self, s: str):
        self.status = s
        if self.engine:
            self.engine.status = s
        log.info(s)

    def boot(self):
        while True:
            try:
                self._boot()
                return
            except Exception as e:
                self.error = str(e)
                self.set_status(f"Error: {e}. Retrying in 60s")
                log.exception("boot failed")
                time.sleep(60)

    def _boot(self):
        self.set_status("Logging in to Upstox with TOTP")
        token = get_token(ENV)
        rest = Rest(token)
        try:
            rest.get("/v2/user/profile")
        except PermissionError:
            token = get_token(ENV, force=True)
            rest = Rest(token)
        self.set_status("Loading Nifty contracts")
        inst = nifty_contracts()
        self.fut_key = inst["future"]
        self.opt_keys = {v: k for k, v in inst["chain"].items()}
        settings = {}
        if SETTINGS.exists():
            try:
                settings = json.loads(SETTINGS.read_text())
            except ValueError:
                pass
        eng = Engine(lot=inst["lot"], step=50, expiry=inst["expiry"], logdir=LOGDIR, settings=settings)
        eng.chain = inst["chain"]
        self.set_status("Loading today's candles")
        now_m = minute_of(dt.datetime.now(IST))
        upto = min(now_m, DAY_MIN)
        idx = [c[:5] for c in to_minute_candles(rest.intraday(INDEX_KEY), upto)]
        fut = {c[0]: c[1:] for c in to_minute_candles(rest.intraday(self.fut_key), upto)} if self.fut_key else {}
        eng.warmup(idx, fut)
        eng.note(f"Connected to Upstox. Paper trading the {inst['expiry']} weekly expiry, lot size {inst['lot']}. "
                 "Strategy: buy the ATM CE on a bullish EMA 9/21 cross and the ATM PE on a bearish one, only when spot agrees with VWAP and RSI shows momentum. "
                 "Fills are simulated at the live bid and ask; no order is sent to the broker.")
        self.engine = eng
        self.subscribed_atm = None
        self.feed = Feed(token, self.on_feed, self.set_status)
        self.feed.subscribe([INDEX_KEY] + ([self.fut_key] if self.fut_key else []), "full")
        self.feed.start()
        self._resubscribe()
        self.set_status("Connecting to the live feed")

    def _resubscribe(self):
        """Keep ATM ±4 strikes subscribed in option_greeks mode so an entry always has a fresh quote."""
        e = self.engine
        if not e or not e.spot:
            return
        atm = round(e.spot / 50) * 50
        if atm == self.subscribed_atm:
            return
        self.subscribed_atm = atm
        keys = [e.chain[(atm + i * 50, t)] for i in range(-4, 5) for t in ("CE", "PE") if (atm + i * 50, t) in e.chain]
        self.feed.subscribe(keys, "option_greeks")

    def on_feed(self, key: str, f: dict):
        e = self.engine
        if not e:
            return
        q = parse(f)
        if key == INDEX_KEY and q["ltp"]:
            e.on_index(q["ltp"])
            self._resubscribe()
        elif key == self.fut_key:
            e.on_future(q["ltp"], q["atp"])
        elif key in self.opt_keys:
            e.on_option(key, q)

    def heartbeat(self):
        while True:
            time.sleep(1)
            e = self.engine
            if not e:
                continue
            try:
                e.heartbeat()
                now = dt.datetime.now(IST)
                if now.date() != e.date and now.time() >= dt.time(8, 45):   # new trading day: fresh login and contracts
                    self.engine = None
                    if self.feed:
                        self.feed.stop = True
                        self.feed.ws and self.feed.ws.close()
                    threading.Thread(target=self.boot, daemon=True).start()
            except Exception:
                log.exception("heartbeat")


A = App()


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=A.boot, daemon=True).start()
    threading.Thread(target=A.heartbeat, daemon=True).start()
    yield


api = FastAPI(lifespan=lifespan)


def state():
    if A.engine:
        return A.engine.snapshot()
    return {"live": True, "status": A.status, "booting": True, "clock": dt.datetime.now(IST).strftime("%H:%M:%S"),
            "candles": [], "trades": [], "log": [], "settings": {}}


@api.get("/")
def index():
    return FileResponse(HERE.parent / "index.html")


@api.get("/api/state")
def get_state():
    return JSONResponse(state())


@api.post("/api/settings")
async def post_settings(body: dict):
    if not A.engine:
        return JSONResponse({"error": "not ready"}, 503)
    P = A.engine.update_settings(body)
    SETTINGS.write_text(json.dumps(P, indent=1))
    return P


@api.post("/api/run")
async def post_run(body: dict):
    if A.engine:
        A.engine.set_run(bool(body.get("run", True)))
    return {"ok": True}


@api.get("/api/trades.csv")
def trades_csv():
    p = A.engine.dir / "trades.csv" if A.engine else None
    return PlainTextResponse(p.read_text(encoding="utf-8") if p and p.exists() else "", media_type="text/csv")


@api.websocket("/ws")
async def ws(sock: WebSocket):
    await sock.accept()
    try:
        while True:
            await sock.send_text(json.dumps(state(), default=str))
            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, RuntimeError):
        pass


if __name__ == "__main__":
    uvicorn.run(api, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")), log_level="warning")
