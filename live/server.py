"""Run:  python server.py   then open http://localhost:8000

Logs in to Upstox, streams live prices for Nifty, Bank Nifty, Sensex and the most
liquid F&O stocks with their near-the-money options, and paper-trades the scalping
strategy across all of them. No orders are ever placed.
"""
from __future__ import annotations

import asyncio
import csv
import io
import zipfile
import hashlib
import hmac
import datetime as dt
import json
import logging
import os
import queue
import secrets
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse, FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from engine import DAY_MIN, IST, Engine, Portfolio, hms, minute_of
import engine as opt_engine
import usengine as stock_engine
import store
import strategy as st
from swing import Scanner, nifty500
import datastore
import practice
import optbuild
from broker import RealTrader
from usengine import USApp
from inengine import INApp
from universe import INDEXES, load_universe, rank_stocks
from upstox import Feed, Rest, cached_token, exchange_code, get_token, oauth_url, parse, to_minute_candles

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
load_dotenv(ENV)                      # optional: on a cloud host the same values come from environment variables
DATA = Path(os.getenv("DATA_DIR", str(HERE)))
DATA.mkdir(parents=True, exist_ok=True)
SETTINGS = DATA / "settings.json"
LOGDIR = DATA / "logs"
DB = store.get(DATA / "optrade.db")     # every screen's trades, signals and decisions, on the same persistent volume
for _book, _dir in (("opt", LOGDIR), ("us", DATA / "logs-us"), ("in", DATA / "logs-in")):
    try:                              # per-day CSV/JSONL folders written by earlier versions: loaded once, files left in place
        if (_n := DB.import_dir(_book, _dir)):
            logging.getLogger("optrade").info("Imported %d days of %s logs from %s into %s", _n, _book, _dir, DB.path)
    except Exception:
        logging.getLogger("optrade").exception("Importing %s logs from %s failed", _book, _dir)
PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
LOGIN_BLOCK = DATA / "login_blocked.json"
# How the server gets the day's Upstox token:
#   oauth  - "Log in with Upstox" button: Upstox's own page, the official flow (no PIN or TOTP handled here)
#   pin    - type the PIN on the dashboard; TOTP generated from UPSTOX_TOTP_SECRET
#   totp   - fully automatic from secrets (UPSTOX_PIN_CODE required)
LOGIN_MODE = os.getenv("UPSTOX_LOGIN", "").lower() or ("pin" if os.getenv("PIN_MODE", "").lower() == "manual" or not os.getenv("UPSTOX_PIN_CODE") else "totp")
MANUAL_PIN = LOGIN_MODE == "pin"
OAUTH_REDIRECT = os.getenv("UPSTOX_OAUTH_REDIRECT") or os.getenv("UPSTOX_REDIRECT_URI", "")
CRED_VARS = ("UPSTOX_USERNAME", "UPSTOX_PASSWORD", "UPSTOX_PIN_CODE", "UPSTOX_TOTP_SECRET", "UPSTOX_CLIENT_ID", "UPSTOX_CLIENT_SECRET", "UPSTOX_REDIRECT_URI")


class LoginBlocked(Exception):
    """Upstox refused the credentials themselves; retrying would only burn PIN attempts and can lock the account."""


def creds_fingerprint() -> str:
    return hashlib.sha256("\x00".join(["optrade-login"] + [os.getenv(v, "") for v in CRED_VARS]).encode()).hexdigest()


def is_credential_error(e: Exception) -> bool:
    name = type(e).__name__
    return "UDAPI" in str(e) or name in ("ValidationError", "ConfigurationError") or "login failed" in str(e).lower()
SESSION = hashlib.sha256((PASSWORD + os.getenv("UPSTOX_CLIENT_SECRET", "") + "optrade").encode()).hexdigest()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scalper")


class App:
    def __init__(self):
        self.pf: Portfolio | None = None
        self.keymap: dict[str, tuple] = {}       # instrument_key -> (engine, "spot" | "fut" | "opt")
        self.opt_subs: dict[str, set] = {}       # sym -> option keys subscribed
        self.sub_atm: dict[str, float] = {}
        self.feed: Feed | None = None
        self.status = "Starting"
        self.error = ""
        self.need_pin = False
        self.pin_error = ""
        self.pins: queue.Queue[str] = queue.Queue(maxsize=1)
        self.need_oauth = False
        self.oauth_error = ""
        self.oauth_states: dict[str, float] = {}
        self.tokens: queue.Queue[str] = queue.Queue(maxsize=1)

    def new_oauth_state(self) -> str:
        now = time.time()
        self.oauth_states = {k: t for k, t in self.oauth_states.items() if now - t < 600}
        st = secrets.token_urlsafe(24)
        self.oauth_states[st] = now
        return st

    def oauth_callback(self, code: str, state: str):
        if not state or self.oauth_states.pop(state, None) is None:
            raise ValueError("This login link has expired or was not started from the dashboard. Press Log in with Upstox again.")
        tok = exchange_code(code, os.getenv("UPSTOX_CLIENT_ID", ""), os.getenv("UPSTOX_CLIENT_SECRET", ""), OAUTH_REDIRECT)
        self.oauth_error = ""
        self.need_oauth = False
        try:
            self.tokens.put_nowait(tok)
        except queue.Full:
            pass

    def _oauth_login(self, force: bool = False) -> str:
        """Wait until the user completes Upstox's official login from the dashboard."""
        if not force and (tok := cached_token()):
            return tok
        while not self.tokens.empty():
            self.tokens.get_nowait()
        self.need_oauth = True
        self.set_status("Waiting for you to log in with Upstox: press the button on the dashboard to start today's session")
        tok = self.tokens.get()
        self.need_oauth = False
        return tok

    def submit_pin(self, pin: str) -> bool:
        if not self.need_pin:
            return False
        try:
            self.pins.put_nowait(pin)
            self.need_pin = False
            self.set_status("Logging in to Upstox with your PIN")
            return True
        except queue.Full:
            return False

    def _pin_login(self, force: bool = False) -> str:
        """Wait for the PIN typed in the dashboard, then make exactly one login attempt with it."""
        if not force and (tok := cached_token()):
            return tok
        while True:
            self.pin_error = self.pin_error or ""
            self.need_pin = True
            self.set_status("Waiting for your Upstox PIN: enter it on the dashboard to start today's session")
            pin = self.pins.get()
            try:
                tok = get_token(ENV, force=True, pin=pin)
                self.pin_error = ""
                return tok
            except Exception as e:
                if not is_credential_error(e):
                    self.pin_error = f"Could not reach Upstox: {e}"
                else:
                    self.pin_error = re.sub(r"\s*💡.*", "", str(e), flags=re.S).replace("Upstox login failed: ", "")
                log.warning("PIN login failed: %s", self.pin_error)
            finally:
                pin = None

    def set_status(self, s: str):
        self.status = s
        if self.pf:
            self.pf.status = s
        log.info(s)

    def boot(self):
        while True:
            try:
                self._boot()
                return
            except LoginBlocked as e:
                self.error = str(e)
                self.set_status(f"Error: Login stopped, not retrying: {e} Fix the Upstox secrets in GitHub and redeploy.")
                return
            except Exception as e:
                self.error = str(e)
                self.set_status(f"Error: {e}. Retrying in 60s")
                log.exception("boot failed")
                time.sleep(60)

    def _login(self, fp: str, force: bool = False) -> str:
        try:
            return get_token(ENV, force=force)
        except Exception as e:
            if not is_credential_error(e):
                raise                                  # network trouble: ordinary retry
            LOGIN_BLOCK.write_text(json.dumps({"fp": fp, "at": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"), "error": str(e)[:300]}))
            raise LoginBlocked(str(e)) from e

    def _boot(self):
        fp = creds_fingerprint()
        if LOGIN_MODE in ("oauth", "pin"):
            login = self._oauth_login if LOGIN_MODE == "oauth" else self._pin_login
            token = login()
            rest = Rest(token)
            try:
                rest.get("/v2/user/profile")
            except PermissionError:
                token = login(force=True)
                rest = Rest(token)
            return self._start(token, rest)
        if LOGIN_BLOCK.exists():
            try:
                blocked = json.loads(LOGIN_BLOCK.read_text())
            except ValueError:
                blocked = {}
            if blocked.get("fp") == fp:
                raise LoginBlocked(f"Upstox rejected these same credentials at {blocked.get('at')}: {blocked.get('error')}")
            LOGIN_BLOCK.unlink(missing_ok=True)   # credentials changed since the failure: one fresh attempt
        self.set_status("Logging in to Upstox with TOTP")
        token = self._login(fp)
        rest = Rest(token)
        try:
            rest.get("/v2/user/profile")
        except PermissionError:
            token = self._login(fp, force=True)
            rest = Rest(token)
        return self._start(token, rest)

    def _start(self, token: str, rest: Rest):
        self.set_status("Loading F&O contracts for indices and stocks")
        unds = load_universe()
        top, basis = rank_stocks(rest, unds, int(os.getenv("STOCKS", "50")))
        chosen = [x for x in INDEXES if x in unds] + top
        settings = {}
        if SETTINGS.exists():
            try:
                settings = json.loads(SETTINGS.read_text())
            except ValueError:
                pass
        pf = Portfolio(LOGDIR, settings)
        keymap: dict[str, tuple] = {}
        upto = min(minute_of(dt.datetime.now(IST)), DAY_MIN)
        for i, sym in enumerate(chosen):
            u = unds[sym]
            self.set_status(f"Loading today's candles ({i + 1}/{len(chosen)}: {u.name})")
            expiry = dt.datetime.fromtimestamp(u.expiry_ms / 1000, IST).date().isoformat()
            e = Engine(pf, sym, u.name, u.kind, u.lot, expiry, u.chain, bse=u.exchange == "BSE")
            idx, vol = [], {}
            try:
                spot = to_minute_candles(rest.intraday(u.spot_key), upto)
                idx = [c[:5] for c in spot]
                if u.kind == "stock":
                    vol = {c[0]: c[1:] for c in spot}                     # stocks carry their own volume
                elif u.fut_key:
                    vol = {c[0]: c[1:] for c in to_minute_candles(rest.intraday(u.fut_key), upto)}
            except Exception as ex:
                log.warning("history for %s failed: %s", sym, ex)
            try:
                pd_ = rest.prev_day(u.spot_key)
                if pd_:
                    e.set_levels(*pd_)
            except Exception as ex:
                log.warning("previous-day levels for %s failed: %s", sym, ex)
            e.warmup(idx, vol)
            pf.engines[sym] = e
            keymap[u.spot_key] = (e, "spot")
            if u.kind == "index" and u.fut_key:
                keymap[u.fut_key] = (e, "fut")
            for k in u.chain.values():
                keymap[k] = (e, "opt")
            time.sleep(0.15)                                              # stay well inside Upstox's request limits
        idx_names = ", ".join(unds[x].name for x in chosen if unds[x].kind == "index")
        pf.note("ALL", f"Connected to Upstox. Paper trading {len(chosen)} underlyings: {idx_names} and the top {len(top)} F&O stocks by {basis}. "
                       "Each uses its nearest expiry and its own lot size. Rules: buy the ATM CE on a bullish EMA 9/21 cross and the ATM PE on a bearish one, "
                       "only when price agrees with VWAP and RSI shows momentum"
                       + (f" and there is at least {pf.P['room']:g} ATR of room to the next resistance or support" if pf.P["roomf"] else "")
                       + (". Second setup, paper only: pivot breakout on 5-minute candles" if pf.P["pivotf"] else "")
                       + (f". No new EMA entries after {pf.P['cutoff']}" if pf.P["cutoff"] else "") + ". Fills are simulated at the live bid and ask"
                       + ("; real orders are ON for Nifty and stock options (1 lot, see the Real orders tab)." if REAL.on else "; real orders are off, so no order is sent to the broker."))
        self.keymap, self.opt_subs, self.sub_atm = keymap, {}, {}
        self.pf = pf
        pf.real = REAL
        REAL.notify = lambda m, k="info", b="": pf.note("ALL", m, k, b)
        REAL.quote = lambda key: (keymap[key][0].quotes.get(key) if key in keymap else None)
        REAL.connect(token)
        self.feed = Feed(token, self.on_feed, self.set_status)
        spot_keys = [unds[x].spot_key for x in chosen] + [unds[x].fut_key for x in chosen if unds[x].kind == "index" and unds[x].fut_key]
        self.feed.subscribe(spot_keys, "full")
        self.feed.start()
        with pf.lock:
            for e in pf.engines.values():
                self._resubscribe(e)
        self.set_status("Connecting to the live feed")

        def fallback():
            ranked, _ = rank_stocks(rest, unds, 200)
            return [{"sym": s, "name": s, "key": unds[s].spot_key} for s in ranked]
        SCAN.start(rest, fallback)
        DL.attach(rest)                  # resumes a history download that a restart or token expiry cut off
        if os.getenv("NSE_ENABLED", "1") == "1":
            IN.start(rest, self.feed, lambda: [{"sym": s, "name": unds[s].name, "key": unds[s].spot_key} for s in rank_stocks(rest, unds, 200)[0]])

    def _resubscribe(self, e: Engine):
        """Keep ATM ±3 strikes subscribed (option_greeks mode) and drop strikes that have drifted far away."""
        a = e.atm()
        if a is None or self.sub_atm.get(e.sym) == a:
            return
        self.sub_atm[e.sym] = a
        want = {e.chain[(k, t)] for k in e.window(3) for t in ("CE", "PE") if (k, t) in e.chain}
        keep = {e.chain[(k, t)] for k in e.window(6) for t in ("CE", "PE") if (k, t) in e.chain}
        have = self.opt_subs.setdefault(e.sym, set())
        watched = e.watch_keys()                       # options still being followed after a signal
        drop = [k for k in have if k not in keep and k not in watched and not (e.pos and e.pos["key"] == k)]
        if drop:
            self.feed.unsubscribe(drop)
            have.difference_update(drop)
        new = list(want - have)
        if new:
            self.feed.subscribe(new, "option_greeks")
            have.update(new)

    def on_feed(self, key: str, f: dict):
        hit = self.keymap.get(key)
        inhit = key in IN.keys
        if not (hit and self.pf) and not inhit:
            return
        q = parse(f)
        if inhit:
            IN.on_feed(key, f, q)
        if not hit or not self.pf:
            return
        e, role = hit
        with self.pf.lock:
            if role == "spot" and q["ltp"]:
                e.on_spot(q["ltp"], q["atp"] if e.kind == "stock" else None)
                self._resubscribe(e)
            elif role == "fut":
                e.on_future(q["ltp"], q["atp"])
            elif role == "opt":
                e.on_option(key, q)

    def heartbeat(self):
        while True:
            time.sleep(1)
            pf = self.pf
            if not pf:
                continue
            try:
                pf.heartbeat()
                now = dt.datetime.now(IST)
                if now.date() != pf.date and now.time() >= dt.time(8, 45):   # new trading day: fresh login, contracts and ranking
                    self.pf = None
                    if self.feed:
                        self.feed.stop = True
                        self.feed.ws and self.feed.ws.close()
                    threading.Thread(target=self.boot, daemon=True).start()
            except Exception:
                log.exception("heartbeat")


A = App()
SCAN = Scanner(DATA, LOGDIR)
REAL = RealTrader(DATA, DB)            # real Upstox orders mirroring the Nifty options paper trades; off until switched on
US = USApp(DATA, int(os.getenv("US_STOCKS", "100")))
IN = INApp(DATA, SCAN, int(os.getenv("NSE_STOCKS", "500")))
HIST = datastore.Store(DATA)
DL = datastore.Downloader(HIST, DATA)
NSE_IDX = [{"sym": "NIFTY", "name": "Nifty 50", "key": "NSE_INDEX|Nifty 50"}, {"sym": "BANKNIFTY", "name": "Nifty Bank", "key": "NSE_INDEX|Nifty Bank"}]


def _n500():
    got = nifty500(DATA / "nifty500.csv")
    return NSE_IDX + [{"sym": u["sym"], "name": u["name"], "key": u["key"]} for u in (got[0] if got else SCAN.universe)]


def _all_nse():
    from universe import _rows
    out = [{"sym": x["trading_symbol"], "name": x.get("name") or x["trading_symbol"], "key": x["instrument_key"]}
           for x in _rows("NSE") if x.get("segment") == "NSE_EQ" and x.get("instrument_type") == "EQ" and x.get("trading_symbol")]
    return NSE_IDX + sorted(out, key=lambda u: u["sym"])


def _us_list():
    from usfeed import UNIVERSE
    return [{"sym": s, "name": s} for s in ["SPY", "QQQ"] + sorted(set(UNIVERSE.values()) - {"SPY", "QQQ"})]


DL.nse_universes = {"nifty500": _n500, "all": _all_nse}
DL.us_universe = _us_list
DL.busy = lambda: str(SCAN.status).startswith("Loading")
SCAN.hist = HIST                         # the swing scanner reads daily candles from the history database first
INSTR = practice.Instruments(DATA)
PCANDLES = practice.Candles(HIST, lambda: DL.rest)
OBM = optbuild.Market(INSTR, lambda: DL.rest, HIST)
OBSAVED = optbuild.Saved(DATA / "builder_strategies.json")


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=A.boot, daemon=True).start()
    threading.Thread(target=A.heartbeat, daemon=True).start()
    if os.getenv("US_ENABLED", "1") == "1":
        US.start()                       # independent of the Upstox login
    DL.resume_us()
    DL.start_scheduler()                 # the daily end-of-day update (Data page settings)
    yield


api = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def authed(cookies) -> bool:
    return not PASSWORD or hmac.compare_digest(cookies.get("optrade", ""), SESSION)


@api.middleware("http")
async def guard(request: Request, call_next):
    # /callback arrives from upstox.com, where the SameSite cookie is not sent; it is protected by the one-time state instead
    if request.url.path in ("/login", "/healthz", "/callback") or authed(request.cookies):
        resp = await call_next(request)
        if resp.headers.get("content-type", "").startswith("text/html"):
            resp.headers["Cache-Control"] = "no-cache"      # pages: always ask for the latest, so a new chart script is picked up
        return resp
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "login required"}, 401)
    return RedirectResponse("/login", 303)


LOGIN = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Nifty Options Scalper</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#00a862;font:16px Inter,system-ui,sans-serif;color:#03140b}
form{background:#fff;padding:28px;border-radius:12px;width:min(340px,90vw);display:grid;gap:12px}h1{margin:0;font-size:26px}
input,button{font:16px inherit;min-height:44px;border-radius:8px;padding:0 12px}input{border:1px solid #b9d5c4}button{border:0;background:#03140b;color:#eafaf2;font-weight:600}p{margin:0;color:#cf2338}</style></head>
<body><form method="post" action="/login"><h1>Nifty options scalper</h1><label for="pw">Password</label><input id="pw" name="password" type="password" autofocus autocomplete="current-password">%s<button>Open dashboard</button></form></body></html>"""


@api.get("/login")
def login_page():
    return HTMLResponse(LOGIN % "")


@api.get("/logout")
def logout():
    """Ends the dashboard session on this device (other devices and the Upstox login are not touched)."""
    r = RedirectResponse("/login", 303)
    r.delete_cookie("optrade", httponly=True, samesite="strict", secure=os.getenv("COOKIE_SECURE", "1") == "1")
    return r


@api.post("/login")
def login(password: str = Form("")):
    if PASSWORD and hmac.compare_digest(password.encode(), PASSWORD.encode()):
        r = RedirectResponse("/", 303)
        r.set_cookie("optrade", SESSION, max_age=30 * 86400, httponly=True, samesite="strict", secure=os.getenv("COOKIE_SECURE", "1") == "1")
        return r
    time.sleep(1)
    return HTMLResponse(LOGIN % "<p>Wrong password.</p>", 401)


@api.get("/healthz")
def healthz():
    pf = A.pf
    return {"ok": True, "status": A.status, "instruments": len(pf.engines) if pf else 0,
            "ticking": sum(1 for e in pf.engines.values() if e.last_tick) if pf else 0, "swing": SCAN.status,
            "db": DB.stats(),
            "real": {"on": REAL.on, "open": bool(REAL.pos), "trades": len(REAL.trades), "net": round(REAL.day_net(), 2)},
            "us": {"status": US.status, "stocks": len(US.pf.engines) if US.pf else 0,
                   "ticking": sum(1 for e in US.pf.engines.values() if e.last_tick) if US.pf else 0, "mode": US.mode},
            "nse": {"status": IN.status, "stocks": len(IN.pf.engines) if IN.pf else 0,
                    "ticking": sum(1 for e in IN.pf.engines.values() if e.last_tick) if IN.pf else 0}}


def state_json(sel: str | None = None) -> str:
    """Everything the dashboard shows: a summary of every instrument plus full detail for the selected one."""
    now = dt.datetime.now(IST)
    base = {"live": True, "clock": hms(now), "marketOpen": 0 <= minute_of(now) < DAY_MIN, "nextIn": 60 - now.second,
            "needPin": A.need_pin, "pinError": A.pin_error, "needOauth": A.need_oauth, "oauthError": A.oauth_error}
    pf = A.pf
    if not pf:
        return json.dumps({**base, "status": A.status, "booting": True, "candles": [], "trades": [], "log": [], "settings": {}, "instruments": [],
                           "real": REAL.state(), "realChecks": REAL.checks(None, now)}, default=str)
    with pf.lock:
        e = pf.engines.get(sel or "") or pf.engines.get("NIFTY") or next(iter(pf.engines.values()), None)
        s = {**base, "status": pf.status, "trades": pf.trades, "log": pf.log[:200], "halt": pf.halt, "run": pf.run, "ended": pf.ended,
             "settings": pf.settings_blob(), "openCount": pf.open_count(), "real": REAL.state(), "realChecks": REAL.checks(pf, now),
             "instruments": [x.summary(now) for x in pf.engines.values()]}
        if e:
            s.update(e.detail(now))
        return json.dumps(s, default=str)


# Returning from upstox.com is a cross-site navigation, so the SameSite=Strict dashboard cookie is withheld on any
# redirect in that chain. A page that navigates on its own starts a same-site request that carries the cookie.
BOUNCE = HTMLResponse('<!DOCTYPE html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url=/"><title>Back to the dashboard</title><p>Back to the dashboard. <a href="/">Continue</a></p>')


@api.get("/upstox/login")
def upstox_login():
    """Send the (dashboard-authenticated) user to Upstox's own login page."""
    if not A.need_oauth:
        return RedirectResponse("/", 303)
    return RedirectResponse(oauth_url(os.getenv("UPSTOX_CLIENT_ID", ""), OAUTH_REDIRECT, A.new_oauth_state()), 303)


@api.get("/callback")
def upstox_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    if error or not code:
        A.oauth_error = f"Upstox login was not completed: {error_description or error or 'no code returned'}"
        return BOUNCE
    try:
        A.oauth_callback(code, state)
    except Exception as e:
        A.oauth_error = str(e)
        log.warning("Upstox login failed: %s", e)
    return BOUNCE


@api.post("/api/pin")
async def post_pin(body: dict):
    pin = str(body.get("pin", "")).strip()
    if not re.fullmatch(r"\d{6}", pin):
        return JSONResponse({"error": "The PIN is 6 digits"}, 400)
    if not A.submit_pin(pin):
        return JSONResponse({"error": "Not waiting for a PIN right now"}, 409)
    return {"ok": True}


STATIC = {"lwc.js": "application/javascript", "charts.js": "application/javascript", "NOTICE.txt": "text/plain", "LICENSE-lightweight-charts.txt": "text/plain"}


@api.get("/static/{name}")
def static_file(name: str):
    """The chart library and its helper (cached a day; the page asks for ?v=<version> to refresh)."""
    if name not in STATIC:
        return JSONResponse({"error": "not found"}, 404)
    return FileResponse(HERE.parent / "static" / name, media_type=STATIC[name], headers={"Cache-Control": "public, max-age=86400"})


@api.get("/")
def index():
    return FileResponse(HERE.parent / "index.html")


@api.get("/api/state")
def get_state(sel: str = ""):
    return Response(state_json(sel), media_type="application/json")


@api.post("/api/settings")
async def post_settings(body: dict):
    if not A.pf:
        return JSONResponse({"error": "not ready"}, 503)
    P = A.pf.update_settings(body)
    SETTINGS.write_text(json.dumps(P, indent=1))
    return P


@api.post("/api/real")
async def real_switch(request: Request):
    """Turn real Upstox orders on or off. Off also closes an open real position."""
    body = await request.json()
    if not isinstance(body.get("on"), bool):
        return JSONResponse({"error": "on must be true or false"}, 400)
    if body["on"] and body.get("confirm") != "REAL":
        return JSONResponse({"error": "confirmation missing"}, 400)
    return REAL.state() if body["on"] == REAL.on else REAL.set_on(body["on"])


@api.post("/api/real/limits")
async def real_limits(body: dict):
    """Change the real-order limits: lots, maxt, dll, max_cost, stocks."""
    try:
        return REAL.set_limits(body)
    except (TypeError, ValueError) as e:
        return JSONResponse({"error": str(e)}, 400)


@api.post("/api/run")
async def post_run(body: dict):
    if A.pf:
        A.pf.set_run(bool(body.get("run", True)))
    return {"ok": True}


@api.get("/api/trades.csv")
def trades_csv():
    rows = [store.flat_trade(t) for t in A.pf.trades] if A.pf else []
    return PlainTextResponse(store.to_csv(opt_engine.TRADE_COLS, rows) if rows else "", media_type="text/csv")


@api.get("/swing")
def swing_page():
    return FileResponse(HERE.parent / "swing.html")


@api.get("/api/swing")
def swing_summary():
    return Response(json.dumps(SCAN.summary(), default=str), media_type="application/json")


@api.get("/api/swing/trades")
def swing_trades():
    return Response(json.dumps(SCAN.past(), default=str), media_type="application/json")


@api.get("/api/swing/trades.csv")
def swing_trades_csv():
    return PlainTextResponse(SCAN.trades_csv(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="swing-backtest-trades.csv"'})


@api.get("/api/swing/chart")
def swing_chart(sym: str = ""):
    c = SCAN.chart(sym)
    return Response(json.dumps(c, default=str), media_type="application/json") if c else JSONResponse({"error": "unknown stock"}, 404)


def _spec_call(fn):
    try:
        return fn()
    except st.SpecError as e:
        return JSONResponse({"error": str(e)}, 400)


@api.post("/api/swing/strategy/parse")
def strategy_parse(body: dict):
    """Plain English -> spec with the offline reader, then a backtest of it on the loaded history."""
    text = str(body.get("text", "")).strip()
    if len(text) < 8:
        return JSONResponse({"error": "Describe the setup in a sentence or two"}, 400)
    return _spec_call(lambda: _keep({**SCAN.try_strategy(st.from_text(text), _opts(body)), "text": text}, _opts(body), text))


def _keep(result: dict, opts: dict, text: str = "") -> dict:
    """Every builder backtest is saved (rules, options, numbers and trades) so it can be reopened and compared later."""
    try:
        result["run_id"] = DB.add_backtest(dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M"), result, opts, text)
    except Exception:
        log.exception("saving a backtest")
    return result


def _opts(body: dict) -> dict:
    """Builder backtest options: timeframe (day, 60m, 15m), a basket (stocks list or an industry) and a date range."""
    return {k: body.get(k) for k in ("tf", "stocks", "industry", "from", "to") if body.get(k)}


@api.post("/api/swing/strategy/test")
def strategy_test(body: dict):
    return _spec_call(lambda: _keep(SCAN.try_strategy(body.get("spec") or {}, _opts(body)), _opts(body)))


@api.get("/api/swing/backtests")
def backtests_list():
    return DB.backtests()


@api.get("/api/swing/backtests/{rid}")
def backtest_get(rid: int):
    r = DB.backtest(rid)
    return r if r else JSONResponse({"error": "no such backtest"}, 404)


@api.get("/api/swing/backtests/{rid}/trades.csv")
def backtest_csv(rid: int):
    r = DB.backtest(rid)
    if not r:
        return JSONResponse({"error": "no such backtest"}, 404)
    cols = ["sym", "name", "setup", "entry_date", "entry", "stop0", "tgt", "exit_date", "exit", "exit_code", "days", "ret_pct", "r",
            "mfe_pct", "mae_pct", "atr", "rsi", "why", "exit_why"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for t in r.get("trades", []):
        w.writerow({k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()})
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", str((r.get("spec") or {}).get("name") or "backtest"))[:40]
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="backtest_{rid}_{name}.csv"'})


@api.post("/api/swing/backtests/{rid}")
def backtest_mark(rid: int, body: dict):
    if body.get("delete"):
        return {"ok": DB.delete_backtest(rid)}
    return {"ok": DB.mark_backtest(rid, body.get("starred"), body.get("note"))}


@api.post("/api/swing/strategy/save")
def strategy_save(body: dict):
    return _spec_call(lambda: {"ok": True, "spec": SCAN.save_strategy(body.get("spec") or {}, str(body.get("text", "")))})


@api.post("/api/swing/strategy/delete")
def strategy_delete(body: dict):
    return {"ok": SCAN.delete_strategy(str(body.get("name", "")))}


@api.get("/api/swing/strategy/language")
def strategy_language():
    return {"indicators": st.INDICATORS, "fields": st.FIELDS, "ops": st.OPS, "builtins": st.BUILTINS}


@api.get("/practice")
def practice_page():
    return FileResponse(HERE.parent / "practice.html")


@api.get("/api/practice/search")
def practice_search(q: str = "", kind: str = ""):
    kinds = {k for k in kind.split(",") if k in practice.KINDS} or None
    return INSTR.search(q[:80], kinds)


def _prange(tf: str, frm: str, to: str):
    try:
        a, b = dt.date.fromisoformat(frm[:10]), dt.date.fromisoformat(to[:10]) if to else dt.datetime.now(IST).date()
    except ValueError:
        raise ValueError("Dates must be YYYY-MM-DD")
    return a, b


@api.get("/api/practice/candles")
def practice_candles(key: str = "", tf: str = "day", frm: str = "", to: str = ""):
    if not key or len(key) > 80:
        return JSONResponse({"error": "Pick an instrument"}, 400)
    try:
        a, b = _prange(tf, frm, to)
        rows, src = PCANDLES.get(key, tf, a, b)
    except PermissionError as e:
        return JSONResponse({"error": str(e)}, 409)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    except Exception as e:
        log.exception("practice candles")
        return JSONResponse({"error": f"Could not load the candles: {str(e)[:200]}"}, 502)
    if not rows:
        return JSONResponse({"error": "No candles for that instrument and range"}, 404)
    return Response(json.dumps({"rows": rows, "src": src, "ov": practice.overlays(practice.panel(rows)), "tf": tf}), media_type="application/json")


@api.post("/api/practice/analyze")
def practice_analyze(body: dict):
    try:
        tf = str(body.get("tf", "day"))
        a, b = _prange(tf, str(body.get("frm", "")), str(body.get("to", "")))
        rows, _ = PCANDLES.get(str(body.get("key", ""))[:80], tf, a, b)
        marks = [m for m in (body.get("marks") or [])[:400] if isinstance(m, dict)]
        r = practice.analyze(rows, tf, marks, str(body.get("label", ""))[:40])
    except PermissionError as e:
        return JSONResponse({"error": str(e)}, 409)
    except (ValueError, st.SpecError) as e:
        return JSONResponse({"error": str(e)}, 400)
    except Exception as e:
        log.exception("practice analyze")
        return JSONResponse({"error": f"Could not analyse: {str(e)[:200]}"}, 500)
    return Response(json.dumps(r, default=float), media_type="application/json")


# ---------- strategy builder (analysis only, no orders) ----------
@api.get("/builder")
def builder_page():
    return FileResponse(HERE.parent / "builder.html")


@api.get("/api/builder/unds")
def builder_unds():
    INSTR.ensure()
    return {"state": INSTR.state, "note": INSTR.note, "items": OBM.underlyings(), "live": bool(DL.rest)}


@api.get("/api/builder/expiries")
def builder_expiries(und: str = ""):
    und = und.upper()[:30]
    return {"und": und, "expiries": OBM.expiries(und), "futures": OBM.futures(und), "spot_key": OBM.spot_key(und)}


@api.get("/api/builder/chain")
def builder_chain(und: str = "", expiry: str = ""):
    try:
        dt.date.fromisoformat(expiry[:10])
    except ValueError:
        return JSONResponse({"error": "Pick an expiry"}, 400)
    return Response(json.dumps(OBM.chain(und.upper()[:30], expiry[:10]), default=float), media_type="application/json")


@api.get("/api/builder/quote")
def builder_quote(keys: str = "", unds: str = ""):
    ks = [k for k in keys.split(",") if k][:200]
    spot = {u: OBM.spot_key(u) for u in unds.upper().split(",") if u}
    q = OBM.ltp(ks + [k for k in spot.values() if k])
    return {"live": bool(DL.rest), "ltp": {k: q[k] for k in ks if k in q}, "spots": {u: q.get(k) for u, k in spot.items() if k and q.get(k)}}


@api.post("/api/builder/analyze")
def builder_analyze(body: dict):
    try:
        legs = optbuild.clean_legs(body.get("legs"))
        unds = list(dict.fromkeys(l["und"] for l in legs))
        stats = OBM.stats(unds)
        r = optbuild.analyze(body, stats)
        r["hist"] = stats
    except Exception as e:
        log.exception("builder analyze")
        return JSONResponse({"error": f"Could not analyse: {str(e)[:200]}"}, 500)
    return Response(json.dumps(r, default=float), media_type="application/json")


@api.post("/api/builder/template")
def builder_template(body: dict):
    try:
        ch = OBM.chain(str(body.get("und", "")).upper()[:30], str(body.get("expiry", ""))[:10])
        legs = optbuild.template(ch, str(body.get("name", "")), int(body.get("width") or 1), max(1, int(body.get("lots") or 1)))
    except (ValueError, TypeError) as e:
        return JSONResponse({"error": str(e)}, 400)
    return Response(json.dumps({"legs": legs, "spot": ch.get("spot")}, default=float), media_type="application/json")


@api.get("/api/builder/templates")
def builder_templates():
    return {"items": [{"id": k, "name": v[0], "legs": len(v[1])} for k, v in optbuild.TEMPLATES.items()]}


@api.post("/api/builder/replay")
def builder_replay(body: dict):
    """What the strategy would have made if entered on a past date, from each leg's real Upstox candles."""
    try:
        r = optbuild.replay(body, PCANDLES.get, OBM.spot_key)
    except PermissionError as e:
        return JSONResponse({"error": str(e)}, 409)
    except Exception as e:
        log.exception("builder replay")
        return JSONResponse({"error": f"Could not replay: {str(e)[:200]}"}, 500)
    if not r.get("ok"):
        return JSONResponse({"error": r.get("error")}, 400)
    return Response(json.dumps(r, default=float), media_type="application/json")


@api.post("/api/builder/chart")
def builder_chart(body: dict):
    """The legs' combined price over time (today, 5 days, 1 month, 3 months, 1 year) from real Upstox candles."""
    try:
        r = optbuild.strategy_chart(body, PCANDLES.get, OBM.spot_key, OBM.futures)
    except PermissionError as e:
        return JSONResponse({"error": str(e)}, 409)
    except Exception as e:
        log.exception("builder chart")
        return JSONResponse({"error": f"Could not draw the strategy chart: {str(e)[:200]}"}, 500)
    if not r.get("ok"):
        return JSONResponse({"error": r.get("error")}, 400)
    return Response(json.dumps(r, default=float), media_type="application/json")


@api.post("/api/builder/margin")
def builder_margin(body: dict):
    rest = DL.rest
    if not rest:
        return JSONResponse({"error": "Log in with Upstox to ask Upstox for the margin"}, 409)
    ins = []
    for l in optbuild.clean_legs(body.get("legs")):
        if l["key"] and l["kind"] in ("option", "future"):
            ins.append({"instrument_key": l["key"], "quantity": int(l["qty"]), "transaction_type": "BUY" if l["side"] > 0 else "SELL", "product": "D"})
    if not ins:
        return JSONResponse({"error": "Only option and future legs from the instrument list have a margin"}, 400)
    try:
        r = rest.s.post(optbuild_api() + "/v2/charges/margin", json={"instruments": ins[:20]}, timeout=20)
        j = r.json()
        if r.status_code >= 400:
            msg = "; ".join(e.get("message", "") for e in j.get("errors") or []) or r.text[:200]
            return JSONResponse({"error": f"Upstox: {msg}"}, 400)
        d = j.get("data") or {}
        return {"required": d.get("required_margin"), "final": d.get("final_margin"), "legs": len(ins), "capped": len(ins) > 20}
    except Exception as e:
        return JSONResponse({"error": f"Upstox margin: {str(e)[:200]}"}, 502)


def optbuild_api() -> str:
    from upstox import API
    return API


@api.get("/api/builder/saved")
def builder_saved():
    return {"items": OBSAVED.all()}


@api.post("/api/builder/saved")
def builder_save(body: dict):
    try:
        return {"items": OBSAVED.put(body)}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)


@api.delete("/api/builder/saved")
def builder_unsave(name: str = ""):
    return {"items": OBSAVED.delete(name[:60])}


@api.get("/data")
def data_page():
    return FileResponse(HERE.parent / "data.html")


@api.get("/api/data/status")
def data_status():
    return DL.status()


@api.post("/api/data/start")
def data_start(body: dict):
    try:
        return DL.start(str(body.get("market", "")), str(body.get("universe", "nifty500")), list(body.get("intervals") or []))
    except (datastore.Busy, ValueError) as e:
        return JSONResponse({"error": str(e)}, 409)
    except Exception as e:
        log.exception("history start")
        return JSONResponse({"error": f"Could not start: {e}"}, 500)


@api.post("/api/data/stop")
def data_stop():
    DL.stop()
    return DL.status()


def _hist_args(market: str, interval: str):
    if market not in datastore.MARKETS or interval not in datastore.INTERVALS:
        raise ValueError("unknown market or interval")


@api.get("/api/data/files")
def data_files(market: str = "nse", interval: str = "day"):
    try:
        _hist_args(market, interval)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    return HIST.files(market, interval)


def _day(x: str) -> str | None:
    x = (x or "").strip()[:10]
    if not x:
        return None
    dt.date.fromisoformat(x)
    return x


@api.get("/api/data/csv")
def data_csv(market: str = "nse", interval: str = "day", sym: str = "", start: str = "", end: str = "", adjusted: int = 1):
    try:
        _hist_args(market, interval)
        a, b = _day(start), _day(end)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    rows = HIST.rows(market, interval, sym, since=a, until=(b + " 23:59" if b and interval != "day" else b), adjust=bool(adjusted)) if sym else []
    if not rows:
        return JSONResponse({"error": "no such stock"}, 404)
    safe = re.sub(r"[^A-Za-z0-9&_.-]", "_", sym)
    rng = f"_{a or rows[0][0][:10]}_{b or rows[-1][0][:10]}" if a or b else ""
    return Response(datastore.csv_text(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{market}_{interval}_{safe}{rng}.csv"'})


class _Pipe(io.RawIOBase):
    """A write-only sink that hands back what was written, so a zip can be streamed while it is built."""

    def __init__(self):
        self.buf = bytearray()

    def writable(self):
        return True

    def write(self, b):
        self.buf += b
        return len(b)

    def take(self):
        out = bytes(self.buf)
        self.buf.clear()
        return out


@api.get("/api/data/zip")
def data_zip(market: str = "nse", interval: str = "day", start: str = "", end: str = "", stocks: str = "", adjusted: int = 1):
    """One CSV per stock for a market and interval (optionally a date range and a list of stocks), zipped and streamed
    straight from the database."""
    try:
        _hist_args(market, interval)
        a, b = _day(start), _day(end)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    have = [f["sym"] for f in HIST.files(market, interval)]
    want = [x for x in re.split(r"[\s,;]+", stocks.upper()) if x]
    syms = [x for x in want if x in set(have)] if want else have
    if not syms:
        return JSONResponse({"error": "nothing stored for those stocks" if want else "nothing downloaded yet"}, 404)
    until = b + " 23:59" if b and interval != "day" else b

    def gen():
        pipe = _Pipe()
        with zipfile.ZipFile(pipe, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
            z.writestr("README.txt", datastore.__doc__)
            for s in syms:
                rows = HIST.rows(market, interval, s, since=a, until=until, adjust=bool(adjusted))
                if rows:
                    z.writestr(f"{market}_{interval}/{re.sub(r'[^A-Za-z0-9&_.-]', '_', s)}.csv", datastore.csv_text(rows))
                yield pipe.take()
        yield pipe.take()
    return StreamingResponse(gen(), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="optrade_{market}_{interval}{"_" + (a or "start") + "_" + (b or "latest") if a or b else ""}.zip"'})


@api.get("/api/data/actions")
def data_actions(sym: str = ""):
    """Splits and bonus issues found for NSE stocks (applied or not, and why), plus the lookup job's progress."""
    return {"job": DL.actions_status(), "actions": HIST.actions("nse", sym.strip().upper() or None)}


@api.post("/api/data/actions/start")
def data_actions_start():
    try:
        return DL.actions_start(resume=DL.ajob.get("state") in ("paused", "stopped") and bool(DL.ajob.get("syms")))
    except datastore.Busy as e:
        return JSONResponse({"error": str(e)}, 409)


@api.post("/api/data/actions/stop")
def data_actions_stop():
    DL.actions_stop()
    return DL.actions_status()


@api.post("/api/data/actions/choose")
def data_actions_choose(body: dict):
    """Override one event: choice 'apply', 'ignore' or '' (automatic)."""
    ch = body.get("choice") or None
    if not HIST.choose_action("nse", str(body.get("sym", "")), str(body.get("date", ""))[:10], ch):
        return JSONResponse({"error": "no such event"}, 404)
    return {"ok": True}


@api.post("/api/data/settings")
def data_settings(body: dict):
    try:
        return DL.save_settings(body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)


@api.get("/api/data/check")
def data_check():
    """SQLite integrity check of the history database (takes a few seconds on a full database)."""
    return HIST.check()


@api.get("/api/data/history.db")
def data_db():
    """A consistent copy of the whole history database (SQLite), for local study."""
    tmp = DATA / "history_snapshot.db"
    tmp.unlink(missing_ok=True)
    d = HIST.disk()
    if d["free"] < d["history"] * 1.2 + datastore.MIN_FREE:
        return JSONResponse({"error": "Not enough free space on the volume to copy the database; download a zip per interval instead"}, 507)
    HIST.snapshot(tmp)
    return FileResponse(tmp, media_type="application/vnd.sqlite3", filename="optrade_history.db")


@api.post("/api/swing/rescan")
async def swing_rescan():
    err = SCAN.rescan()
    return JSONResponse({"error": err}, 429) if err else {"ok": True}


COLS = {"opt": (opt_engine.TRADE_COLS, opt_engine.SIGNAL_COLS), "us": (stock_engine.TRADE_COLS, stock_engine.SIGNAL_COLS),
        "in": (stock_engine.TRADE_COLS, stock_engine.SIGNAL_COLS)}


@api.get("/api/logs")
def list_logs(book: str = "opt"):
    """Days with saved logs, newest first: trades, net P&L, signals and decisions per day. book: opt, us or in."""
    return DB.days(book) if book in COLS else []


def _zip_logs(book: str, prefix: str, readme: str, start: str, end: str) -> Response:
    """The chosen days from the log database, as one folder of trades.csv, signals.csv and decisions.jsonl per day."""
    tc, sc = COLS[book]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for d in sorted(x["date"] for x in DB.days(book)):
            if (start and d < start) or (end and d > end):
                continue
            for name, body in DB.export_day(book, d, tc, sc).items():
                z.writestr(f"{prefix}/{d}/{name}", body)
        z.writestr(f"{prefix}/README.txt", readme)
    name = f"{prefix}-{start or 'all'}{'-to-' + end if end else ''}.zip"
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@api.get("/api/logs.zip")
def logs_zip(start: str = "", end: str = ""):
    """Every saved day (or the days from start to end, YYYY-MM-DD) as one zip: trades.csv, signals.csv, decisions.jsonl per day."""
    return _zip_logs("opt", "optrade-logs", LOG_README, start, end)


@api.get("/api/optrade.db")
def db_download():
    """The whole log database (SQLite) as one file: every screen, every day. Open it with any SQLite tool."""
    return Response(DB.backup_bytes(), media_type="application/vnd.sqlite3",
                    headers={"Content-Disposition": f'attachment; filename="optrade-{dt.date.today().isoformat()}.db"'})


LOG_README = """Optrade paper-trading logs, one folder per trading day (IST).
All logs live in one SQLite database on the app's persistent volume; these files are exported from it on download.
The whole database is at /api/optrade.db (tables trades, signals, decisions, swing_days; each row's full record is JSON).
swing_signals.csv / swing_active.json: the swing scanner's final setups and open swing trades after that day's close.

trades.csv       One row per closed paper trade. f_* columns are the market at entry (EMA, VWAP, RSI, option quote,
                 spread, delta, IV). mfe_pct / mae_pct are the best and worst premium reached while held, as % of entry.
                 exit_code: target, stop, trail_stop, time_stop, opposite, square_off, close. settings = rules in force.
signals.csv      Every EMA 9/21 cross after warm-up, taken or skipped, with the skip code (vwap, rsi_high, rsi_low, spread,
                 budget, max_open, trade_cap, loss_limit, disabled, paused, cooldown, late, no_quote, stale_quote) and the
                 ATM option's mid price at the signal (px0) and 5/10/15 minutes later, plus its best and worst in 15 minutes.
                 Compare ret*_pct of skipped vs taken rows to see what each filter keeps out.
decisions.jsonl  The dashboard's decision log, one JSON object per line; "data" holds the same fields in structured form.
trades_old_*.csv Trades written by an earlier version, in its older column layout.
"""


US_README = """Optrade US stock scalper paper-trading logs, one folder per New York trading day. Times are New York time.
Exported from the app's log database (SQLite on its persistent volume); the whole database is at /api/optrade.db.

trades.csv       One row per closed paper trade (side long or short). f_* columns are the market at entry (EMA, VWAP, RSI,
                 bid/ask when streamed, beta, typical daily range, data source). mfe_pct / mae_pct are the best and worst move
                 while held, as % of entry in the trade's favour. exit_code: target, stop, trail_stop, time_stop, opposite,
                 square_off, close. chg = SEC fee + FINRA TAF on the sell leg (commission-free broker assumed).
signals.csv      Every EMA 9/21 cross, taken or skipped, with the skip code (early, late, no_shorts, cooldown, paused, disabled,
                 loss_limit, trade_cap, max_open, vwap, rsi_high, rsi_low, spread, budget) and the stock price at the signal
                 (px0) and 5/10/15 minutes later; ret*_pct are signed in the signal's direction.
decisions.jsonl  The dashboard's decision log, one JSON object per line.
"""


IN_README = US_README.replace("US stock scalper", "NSE stock scalper").replace("New York trading day. Times are New York time.", "NSE trading day. Times are IST.") \
    .replace("chg = SEC fee + FINRA TAF on the sell leg (commission-free broker assumed).", "chg = estimated intraday (MIS) charges: brokerage, STT, exchange, SEBI, stamp duty, GST.") \
    .replace("bid/ask when streamed", "bid/ask") + "\nPrices, bid/ask and VWAP come from the Upstox feed. The universe and its beta/turnover are in the first decision-log line.\n"


def stock_routes(prefix: str, app, page: str, readme: str, zipname: str):
    """The same endpoints for each stock scalper: /<prefix> page, state, settings, run, today's CSV, logs zip, websocket."""

    @api.get(f"/{prefix}", name=f"{prefix}_page")
    def page_():
        return FileResponse(HERE.parent / page)

    @api.get(f"/api/{prefix}/state", name=f"{prefix}_state")
    def state_(sel: str = ""):
        return Response(json.dumps(app.state(sel), default=str), media_type="application/json")

    @api.post(f"/api/{prefix}/settings", name=f"{prefix}_settings")
    async def settings_(body: dict):
        try:
            return app.save_settings(body)
        except RuntimeError:
            return JSONResponse({"error": "not ready"}, 503)

    @api.post(f"/api/{prefix}/run", name=f"{prefix}_run")
    async def run_(body: dict):
        if app.pf:
            app.pf.set_run(bool(body.get("run", True)))
        return {"ok": True}

    @api.get(f"/api/{prefix}/trades.csv", name=f"{prefix}_csv")
    def csv_():
        rows = [store.flat_trade(t) for t in app.pf.trades] if app.pf else []
        return PlainTextResponse(store.to_csv(stock_engine.TRADE_COLS, rows) if rows else "", media_type="text/csv")

    @api.get(f"/api/{prefix}/logs", name=f"{prefix}_days")
    def days_():
        return DB.days(prefix)

    @api.get(f"/api/{prefix}/logs.zip", name=f"{prefix}_zip")
    def zip_(start: str = "", end: str = ""):
        return _zip_logs(prefix, zipname, readme, start, end)

    @api.websocket(f"/ws-{prefix}", name=f"{prefix}_ws")
    async def ws_(sock: WebSocket):
        if not authed(sock.cookies):
            await sock.close(code=4401)
            return
        await sock.accept()
        sel = {"s": sock.query_params.get("sel", "")}

        async def reader():
            while True:
                try:
                    sel["s"] = str(json.loads(await sock.receive_text()).get("sel", ""))[:30]
                except ValueError:
                    pass

        task = asyncio.create_task(reader())
        try:
            while True:
                await sock.send_text(json.dumps(app.state(sel["s"]), default=str))
                await asyncio.sleep(0.5)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            task.cancel()


stock_routes("us", US, "us.html", US_README, "optrade-us-logs")
stock_routes("in", IN, "us.html", IN_README, "optrade-nse-logs")


@api.websocket("/ws")
async def ws(sock: WebSocket):
    if not authed(sock.cookies):
        await sock.close(code=4401)
        return
    await sock.accept()
    sel = {"s": sock.query_params.get("sel", "")}

    async def reader():                       # the dashboard tells us which instrument is selected
        while True:
            try:
                sel["s"] = str(json.loads(await sock.receive_text()).get("sel", ""))[:40]
            except ValueError:
                pass

    task = asyncio.create_task(reader())
    try:
        while True:
            await sock.send_text(state_json(sel["s"]))
            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        task.cancel()


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost") and len(PASSWORD) < 10:
        raise SystemExit("Set DASHBOARD_PASSWORD (10+ characters) before exposing the dashboard beyond this machine.")
    uvicorn.run(api, host=host, port=int(os.getenv("PORT", "8000")), log_level="warning")
