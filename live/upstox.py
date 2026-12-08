"""Upstox access: TOTP login (batpool/upstox-totp), REST history, instruments and the V3 market feed."""
from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import requests
import websocket
from google.protobuf import json_format
from upstox_client.feeder.proto import MarketDataFeedV3_pb2 as pb
from upstox_totp import UpstoxTOTP

from engine import IST, minute_of

API = "https://api.upstox.com"
INDEX_KEY = "NSE_INDEX|Nifty 50"
INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
HERE = Path(__file__).resolve().parent
TOKEN_FILE = Path(os.getenv("DATA_DIR", str(HERE))) / ".token.json"
log = logging.getLogger("upstox")


# ---------- login ----------
def cached_token() -> str | None:
    """Today's saved access token, if any. Upstox tokens expire at 03:30 IST the next morning."""
    today = dt.datetime.now(IST).date().isoformat()
    try:
        saved = json.loads(TOKEN_FILE.read_text())
        if saved.get("date") == today and saved.get("token"):
            return saved["token"]
    except (ValueError, OSError):
        pass
    return None


def get_token(env_file: Path, force: bool = False, pin: str | None = None) -> str:
    """Return today's access token, logging in with TOTP when there is none.
    pin: a PIN typed in the dashboard; used for this one login, never written anywhere."""
    today = dt.datetime.now(IST).date().isoformat()
    if not force and (tok := cached_token()):
        return tok
    # Build the client from raw values. UpstoxTOTP.from_env_file() base64-encodes the PIN and the login
    # call encodes it again, so Upstox would receive a scrambled PIN (upstox-totp 1.0.8).
    env = lambda k, d="": os.getenv(k, d)
    upx = UpstoxTOTP(
        username=env("UPSTOX_USERNAME"),
        password=env("UPSTOX_PASSWORD"),
        pin_code=pin if pin is not None else env("UPSTOX_PIN_CODE"),
        totp_secret=env("UPSTOX_TOTP_SECRET"),
        client_id=env("UPSTOX_CLIENT_ID"),
        client_secret=env("UPSTOX_CLIENT_SECRET"),
        redirect_uri=env("UPSTOX_REDIRECT_URI"),
        debug=env("UPSTOX_DEBUG", "false").lower() in ("true", "1", "yes", "on"),
        sleep_time=int(env("UPSTOX_SLEEP_TIME", "1000")),
    )
    res = upx.app_token.get_access_token()
    if not res.success or not res.data:
        raise RuntimeError(f"Upstox login failed: {getattr(res, 'error', None) or res}")
    token = res.data.access_token
    TOKEN_FILE.write_text(json.dumps({"date": today, "token": token}))
    try:
        TOKEN_FILE.chmod(0o600)
    except OSError:
        pass
    log.info("Logged in to Upstox as %s", res.data.user_id)
    return token


AUTH_DIALOG = "https://api.upstox.com/v2/login/authorization/dialog"


def oauth_url(client_id: str, redirect_uri: str, state: str) -> str:
    """Upstox's own login page. The user types mobile, OTP and PIN there; we never see them."""
    from urllib.parse import urlencode
    return AUTH_DIALOG + "?" + urlencode({"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "state": state})


def exchange_code(code: str, client_id: str, client_secret: str, redirect_uri: str) -> str:
    """Swap the one-time code from Upstox's redirect for today's access token, and cache it."""
    r = requests.post(API + "/v2/login/authorization/token", timeout=20,
                      headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
                      data={"code": code, "client_id": client_id, "client_secret": client_secret,
                            "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200 or not j.get("access_token"):
        errs = j.get("errors") or [{}]
        msg = "; ".join(f"{e.get('errorCode', '')} {e.get('message', '')}".strip() for e in errs) or f"HTTP {r.status_code}"
        raise RuntimeError(f"Upstox did not issue a token: {msg}")
    save_token(j["access_token"])
    log.info("Logged in to Upstox through the official login page")
    return j["access_token"]


def save_token(token: str):
    TOKEN_FILE.write_text(json.dumps({"date": dt.datetime.now(IST).date().isoformat(), "token": token}))
    try:
        TOKEN_FILE.chmod(0o600)
    except OSError:
        pass


class Rest:
    def __init__(self, token: str):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    def get(self, path: str) -> dict:
        r = self.s.get(API + path, timeout=20)
        if r.status_code == 401:
            raise PermissionError("Upstox rejected the access token (401)")
        r.raise_for_status()
        return r.json()

    def intraday(self, key: str) -> list[list]:
        """Today's 1-minute candles, oldest first: [ts, o, h, l, c, vol, oi]."""
        j = self.get(f"/v3/historical-candle/intraday/{quote(key, safe='')}/minutes/1")
        return list(reversed(j.get("data", {}).get("candles", [])))


# ---------- instruments ----------
def nifty_contracts() -> dict:
    """Nearest-expiry Nifty options, the near-month future and the lot size, from Upstox's instrument master."""
    r = requests.get(INSTRUMENTS_URL, timeout=60)
    r.raise_for_status()
    rows = json.loads(gzip.decompress(r.content))
    now_ms = time.time() * 1000
    fo = [x for x in rows if x.get("segment") == "NSE_FO" and x.get("underlying_key") == INDEX_KEY and (x.get("expiry") or 0) >= now_ms]
    if not fo:
        raise RuntimeError("No live Nifty F&O contracts found in the instrument master")
    futs = sorted((x for x in fo if x.get("instrument_type") == "FUT"), key=lambda x: x["expiry"])
    opts = [x for x in fo if x.get("instrument_type") in ("CE", "PE")]
    exp = min(x["expiry"] for x in opts)
    chain = {(int(x["strike_price"]), x["instrument_type"]): x["instrument_key"] for x in opts if x["expiry"] == exp}
    lot = int(next(x for x in opts if x["expiry"] == exp).get("lot_size") or 75)
    exp_date = dt.datetime.fromtimestamp(exp / 1000, IST).date()
    return {"chain": chain, "future": futs[0]["instrument_key"] if futs else None, "lot": lot, "expiry": exp_date.isoformat()}


def to_minute_candles(raw: list[list], upto: int) -> list[tuple]:
    out = []
    for ts, o, h, l, c, *_ in raw:
        m = minute_of(dt.datetime.fromisoformat(ts).astimezone(IST))
        if 0 <= m < upto:
            out.append((m, float(o), float(h), float(l), float(c), float(_[0]) if _ else 0.0))
    return out


# ---------- live feed ----------
class Feed:
    """Market Data Feed V3 over a TLS-verified websocket, with automatic reconnect."""

    URL = "wss://api.upstox.com/v3/feed/market-data-feed"

    def __init__(self, token: str, on_message, on_status):
        self.token, self.on_message, self.on_status = token, on_message, on_status
        self.subs: dict[str, set] = {}
        self.ws: websocket.WebSocketApp | None = None
        self.stop = False

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="upstox-feed").start()

    def _loop(self):
        delay = 2
        while not self.stop:
            self.ws = websocket.WebSocketApp(self.URL, header={"Authorization": f"Bearer {self.token}"},
                                             on_open=self._open, on_message=self._msg,
                                             on_error=lambda ws, e: self.on_status(f"Feed error: {e}"),
                                             on_close=lambda ws, *a: self.on_status("Feed disconnected, reconnecting"))
            self.ws.run_forever(ping_interval=20, ping_timeout=10)
            if self.stop:
                break
            time.sleep(delay)
            delay = min(delay * 2, 30)

    def _open(self, ws):
        self.on_status("Live: Upstox feed connected")
        for mode, keys in self.subs.items():
            self._send("sub", list(keys), mode)

    def _send(self, method, keys, mode):
        if not keys or not self.ws or not self.ws.sock:
            return
        req = {"guid": str(uuid.uuid4()), "method": method, "data": {"mode": mode, "instrumentKeys": keys}}
        try:
            self.ws.send(json.dumps(req).encode(), opcode=websocket.ABNF.OPCODE_BINARY)
        except Exception as e:  # socket closing; _open resubscribes
            log.warning("subscribe failed: %s", e)

    def subscribe(self, keys, mode):
        new = [k for k in keys if k not in self.subs.setdefault(mode, set())]
        self.subs[mode].update(new)
        self._send("sub", new, mode)

    def _msg(self, ws, data):
        if isinstance(data, str):
            return
        try:
            d = json_format.MessageToDict(pb.FeedResponse.FromString(data))
        except Exception as e:
            log.warning("bad feed message: %s", e)
            return
        for key, f in (d.get("feeds") or {}).items():
            self.on_message(key, f)


def parse(f: dict) -> dict:
    """Flatten one feed entry (ltpc, full or option_greeks mode) to ltp/bid/ask/atp/delta/iv."""
    ff = f.get("fullFeed", {})
    node = ff.get("marketFF") or ff.get("indexFF") or f.get("firstLevelWithGreeks") or f
    ltpc = node.get("ltpc", {})
    q = {"ltp": ltpc.get("ltp")}
    depth = node.get("firstDepth") or ((node.get("marketLevel") or {}).get("bidAskQuote") or [{}])[0]
    if depth:
        q["bid"] = depth.get("bidP") or None
        q["ask"] = depth.get("askP") or None
    g = node.get("optionGreeks") or {}
    q["delta"] = g.get("delta")
    iv = node.get("iv")
    q["iv"] = iv * 100 if iv and iv < 3 else iv     # feed sends IV as a fraction on some segments
    q["atp"] = node.get("atp")
    return q
