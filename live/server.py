"""Run:  python server.py   then open http://localhost:8000

Logs in to Upstox with TOTP, streams live Nifty, futures and ATM option quotes,
and paper-trades the scalping strategy. No orders are ever placed.
"""
from __future__ import annotations

import asyncio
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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from engine import DAY_MIN, IST, Engine, minute_of
from upstox import INDEX_KEY, Feed, Rest, cached_token, exchange_code, get_token, oauth_url, nifty_contracts, parse, to_minute_candles

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
load_dotenv(ENV)                      # optional: on a cloud host the same values come from environment variables
DATA = Path(os.getenv("DATA_DIR", str(HERE)))
DATA.mkdir(parents=True, exist_ok=True)
SETTINGS = DATA / "settings.json"
LOGDIR = DATA / "logs"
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
        self.engine: Engine | None = None
        self.feed: Feed | None = None
        self.status = "Starting"
        self.error = ""
        self.fut_key = None
        self.opt_keys: dict[str, tuple] = {}
        self.subscribed_atm = None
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
        if self.engine:
            self.engine.status = s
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


api = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def authed(cookies) -> bool:
    return not PASSWORD or hmac.compare_digest(cookies.get("optrade", ""), SESSION)


@api.middleware("http")
async def guard(request: Request, call_next):
    # /callback arrives from upstox.com, where the SameSite cookie is not sent; it is protected by the one-time state instead
    if request.url.path in ("/login", "/healthz", "/callback") or authed(request.cookies):
        return await call_next(request)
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
    return {"ok": True, "status": A.status}


def state():
    s = A.engine.snapshot() if A.engine else {"live": True, "status": A.status, "booting": True, "clock": dt.datetime.now(IST).strftime("%H:%M:%S"),
                                              "candles": [], "trades": [], "log": [], "settings": {}}
    s["needPin"] = A.need_pin
    s["pinError"] = A.pin_error
    s["needOauth"] = A.need_oauth
    s["oauthError"] = A.oauth_error
    return s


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
    if not authed(sock.cookies):
        await sock.close(code=4401)
        return
    await sock.accept()
    try:
        while True:
            await sock.send_text(json.dumps(state(), default=str))
            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, RuntimeError):
        pass


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost") and len(PASSWORD) < 10:
        raise SystemExit("Set DASHBOARD_PASSWORD (10+ characters) before exposing the dashboard beyond this machine.")
    uvicorn.run(api, host=host, port=int(os.getenv("PORT", "8000")), log_level="warning")
