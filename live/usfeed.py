"""US market data from Yahoo Finance: no account or key.

- rank(): picks the day's universe, the most liquid of a list of typically high-beta US stocks, by beta to SPY
  over the last 60 sessions and average dollar volume over the last 20.
- minute_bars(): 1-minute regular-session bars (today and earlier days) for warm-up and for polling.
- Stream: Yahoo's public price streamer (websocket, base64 protobuf PricingData), decoded here without
  generated code. If it is silent, the app falls back to polling minute bars.
Yahoo's endpoints are unofficial: they can change or rate-limit without notice.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import math
import struct
import threading
import time
from zoneinfo import ZoneInfo

import requests
import websocket

ET = ZoneInfo("America/New_York")
log = logging.getLogger("us")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "application/json,text/plain,*/*"}

# Liquid US stocks that usually run with a beta well above the market. rank() keeps the best of them each day.
CANDIDATES = {
    "NVDA": "NVIDIA", "TSLA": "Tesla", "AMD": "AMD", "META": "Meta", "AMZN": "Amazon", "AAPL": "Apple", "MSFT": "Microsoft",
    "GOOGL": "Alphabet", "NFLX": "Netflix", "AVGO": "Broadcom", "PLTR": "Palantir", "COIN": "Coinbase", "MSTR": "Strategy",
    "SMCI": "Super Micro", "MU": "Micron", "SHOP": "Shopify", "UBER": "Uber", "ARM": "Arm", "MRVL": "Marvell", "CRWD": "CrowdStrike",
    "SNOW": "Snowflake", "HOOD": "Robinhood", "SOFI": "SoFi", "RIVN": "Rivian", "MARA": "MARA Holdings", "RIOT": "Riot Platforms",
    "INTC": "Intel", "BA": "Boeing", "ABNB": "Airbnb", "PYPL": "PayPal", "DKNG": "DraftKings", "AFRM": "Affirm", "ROKU": "Roku",
    "XYZ": "Block", "UPST": "Upstart", "CVNA": "Carvana", "APP": "AppLovin", "TSM": "TSMC", "QCOM": "Qualcomm", "LRCX": "Lam Research",
    "AMAT": "Applied Materials", "KLAC": "KLA", "ON": "ON Semi", "DELL": "Dell", "ORCL": "Oracle", "NOW": "ServiceNow",
    "PANW": "Palo Alto", "NET": "Cloudflare", "DDOG": "Datadog", "ZS": "Zscaler", "CRM": "Salesforce", "ADBE": "Adobe",
    "RBLX": "Roblox", "PINS": "Pinterest", "SNAP": "Snap", "IONQ": "IonQ", "RKLB": "Rocket Lab", "SOUN": "SoundHound",
    "CCL": "Carnival", "UAL": "United Airlines", "DAL": "Delta", "FCX": "Freeport", "ENPH": "Enphase", "F": "Ford", "GM": "GM",
    "WDC": "Western Digital", "STX": "Seagate", "ANET": "Arista", "VRT": "Vertiv", "CEG": "Constellation", "OKLO": "Oklo",
}


# The broad list: large, heavily traded US stocks (S&P 100, Nasdaq 100 and other high-volume names). rank() keeps the n with the
# most 20-day dollar volume each morning; the older high-beta list above is part of it.
_BROAD = ("AAPL MSFT NVDA AMZN GOOGL GOOG META AVGO TSLA BRK-B JPM LLY V UNH XOM MA JNJ PG HD COST ABBV WMT NFLX BAC CRM KO ORCL CVX MRK "
          "AMD PEP TMO ADBE LIN ACN MCD CSCO ABT WFC DIS INTU QCOM IBM GE TXN CAT VZ AMGN PFE NOW ISRG DHR PM UNP CMCSA GS SPGI NEE RTX "
          "HON LOW T AMAT BKNG UBER PGR MS AXP ELV BLK SYK SCHW COP LMT TJX VRTX MDT PLD C BSX MU ADI REGN SBUX MMC CB PANW LRCX KLAC "
          "GILD DE BMY ADP ANET SO MDLZ CI ICE MO DUK SHW CME PYPL ABNB MRVL SNPS CDNS CRWD MAR ORLY APH CTAS MCK EQIX WM TDG FTNT "
          "NKE INTC BA PLTR COIN MSTR SMCI SHOP ARM SNOW HOOD SOFI RIVN MARA RIOT DKNG AFRM ROKU XYZ UPST CVNA APP TSM DELL NET DDOG "
          "ZS RBLX PINS SNAP IONQ RKLB SOUN CCL UAL DAL FCX ENPH F GM WDC STX VRT CEG OKLO ON MCHP NXPI MPWR TEAM WDAY TTD ADSK "
          "DASH LULU MELI PDD BIDU JD BABA NIO LCID AAL NCLH RCL LVS WYNN MGM OXY SLB HAL DVN EOG MPC VLO PSX KMI WMB "
          "AMT CCI O SPG GLD SLV").split()


# Used when Yahoo's daily data can't be had: usually liquid and high-beta, by recent typical dollar volume.
FALLBACK = ["NVDA", "TSLA", "AMD", "META", "AMZN", "AVGO", "PLTR", "MSFT", "AAPL", "NFLX", "MU", "COIN", "MSTR", "SMCI", "HOOD",
            "APP", "UBER", "SHOP", "CRWD", "ARM", "MRVL", "ANET", "VRT", "ORCL", "INTC", "SOFI", "MARA", "RKLB", "IONQ", "DKNG"]


UNIVERSE = {**{k: k for k in _BROAD}, **CANDIDATES}
for _etf in ("GLD", "SLV"):                       # funds are not stocks
    UNIVERSE.pop(_etf, None)


class Yahoo:
    HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(UA)
        self.lock = threading.Lock()
        self.last = 0.0

    def chart(self, sym: str, rng: str, interval: str, extra: dict | None = None) -> dict:
        err = None
        for attempt in range(4):
            with self.lock:                                   # at most ~3 requests a second, all threads together
                wait = self.last + 0.35 - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            host = self.HOSTS[attempt % 2]
            try:
                r = self.s.get(f"{host}/v8/finance/chart/{sym}", params={"range": rng, "interval": interval, "includePrePost": "false", **(extra or {})}, timeout=15)
                if r.status_code in (401, 403, 429):
                    raise Refused(f"Yahoo refused the request (HTTP {r.status_code})")   # retrying would only hammer it
                r.raise_for_status()
                res = (r.json().get("chart") or {}).get("result") or []
                if not res:
                    raise ValueError(f"no data for {sym}")
                return res[0]
            except Refused:
                raise
            except (requests.RequestException, ValueError) as e:
                err = str(e)
                time.sleep(1 + attempt)
        raise RuntimeError(f"Yahoo chart {sym}: {err}")

    def splits(self, sym: str) -> list[dict]:
        """Splits and bonus issues Yahoo lists for a symbol (an NSE stock is SYMBOL.NS): [{date (exchange-local), ratio}],
        ratio = shares after / before (a 1:1 bonus is 2)."""
        r = self.chart(sym, "max", "3mo", {"events": "split"})
        tz = (r.get("meta") or {}).get("exchangeTimezoneName") or "Asia/Kolkata"
        from zoneinfo import ZoneInfo
        out = []
        for e in ((r.get("events") or {}).get("splits") or {}).values():
            try:
                n, dd = float(e["numerator"]), float(e["denominator"])
                if n > 0 and dd > 0:
                    out.append({"date": dt.datetime.fromtimestamp(int(e["date"]), ZoneInfo(tz)).date().isoformat(), "ratio": n / dd})
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(out, key=lambda e: e["date"])

    def minute_bars(self, sym: str, rng: str = "5d") -> tuple[list[dict], dict]:
        """Regular-session 1-minute bars, oldest first: {d (ET date), m (minutes from 09:30), o, h, l, c, v}. Also the meta block."""
        r = self.chart(sym, rng, "1m")
        ts = r.get("timestamp") or []
        q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
        out = []
        for i, t in enumerate(ts):
            o, h, l, c, v = (q.get(k, [None] * len(ts))[i] for k in ("open", "high", "low", "close", "volume"))
            if None in (o, h, l, c):
                continue
            w = dt.datetime.fromtimestamp(t, ET)
            m = w.hour * 60 + w.minute - 570
            if 0 <= m < 390:
                out.append({"d": w.date(), "m": m, "o": o, "h": h, "l": l, "c": c, "v": v or 0})
        return out, r.get("meta") or {}

    def daily(self, sym: str) -> list[tuple]:
        r = self.chart(sym, "6mo", "1d")
        ts = r.get("timestamp") or []
        q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
        out = []
        for i, t in enumerate(ts):
            c, v, h, l = q["close"][i], q["volume"][i], q["high"][i], q["low"][i]
            if c is not None and v is not None:
                out.append((dt.datetime.fromtimestamp(t, ET).date(), c, v, h, l))
        return out


class Refused(RuntimeError):
    """Yahoo answered 401/403/429: it is refusing this client for now."""


def _beta(stock: list[tuple], spy: dict, n: int = 60) -> float | None:
    rows = [(d, c) for d, c, *_ in stock if d in spy]
    rs, rm = [], []
    for (d0, c0), (d1, c1) in zip(rows, rows[1:]):
        if c0 and spy[d0]:
            rs.append(c1 / c0 - 1)
            rm.append(spy[d1] / spy[d0] - 1)
    rs, rm = rs[-n:], rm[-n:]
    if len(rs) < 30:
        return None
    ms, mm = sum(rs) / len(rs), sum(rm) / len(rm)
    cov = sum((a - ms) * (b - mm) for a, b in zip(rs, rm))
    var = sum((b - mm) ** 2 for b in rm)
    return cov / var if var else None


def rank(y: Yahoo, n: int, cache_path, status=lambda s: None) -> list[dict]:
    """The day's universe: the n stocks of the broad liquid list (UNIVERSE) with the most 20-day dollar volume."""
    today = dt.datetime.now(ET).date().isoformat()
    try:
        c = json.loads(cache_path.read_text())
        if c.get("date") == today and len(c.get("rows", [])) >= n:
            return c["rows"][:n]
    except (OSError, ValueError):
        pass
    try:
        spy = {d: c for d, c, *_ in y.daily("SPY")}
    except Exception as e:
        log.warning("US ranking unavailable: %s", e)
        status(f"Yahoo refused the daily data ({e}); using the fixed list of liquid high-beta stocks")
        fb = FALLBACK + [x for x in UNIVERSE if x not in FALLBACK]
        return [{"sym": s_, "name": UNIVERSE[s_], "beta": None, "dollar_vol": None, "range_pct": None, "fixed": True} for s_ in fb[:n]]
    rows = []
    for i, (sym, name) in enumerate(UNIVERSE.items()):
        status(f"Ranking US stocks by liquidity ({i + 1}/{len(UNIVERSE)}: {sym})")
        try:
            d = y.daily(sym)
        except Exception as e:
            log.warning("daily %s: %s", sym, e)
            continue
        if len(d) < 40:
            continue
        b = _beta(d, spy)
        last = d[-20:]
        dv = sum(c * v for _, c, v, *_ in last) / len(last)
        atr = sum((h - l) / c for _, c, _, h, l in last if h and l and c) / len(last) * 100
        if b is not None or len(d) >= 40:
            rows.append({"sym": sym, "name": name, "beta": round(b, 2) if b is not None else None, "dollar_vol": dv, "range_pct": round(atr, 2), "close": d[-1][1]})
    pick = sorted(rows, key=lambda r: -r["dollar_vol"])[:n]
    try:
        cache_path.write_text(json.dumps({"date": today, "rows": pick}))
    except OSError:
        pass
    return pick


# ---------- Yahoo streamer: protobuf wire format, decoded by hand ----------
F_FLOAT = {2: "price", 8: "change_pct", 10: "day_high", 11: "day_low", 12: "change", 15: "open", 16: "prev_close", 23: "bid", 25: "ask"}
F_INT = {3: "time", 7: "market_hours", 9: "day_volume", 22: "last_size", 24: "bid_size", 26: "ask_size"}


def _varint(b: bytes, i: int) -> tuple[int, int]:
    x = s = 0
    while True:
        c = b[i]
        i += 1
        x |= (c & 0x7F) << s
        if c < 0x80:
            return x, i
        s += 7


def decode_pricing(b: bytes) -> dict:
    """PricingData -> {id, price, time (ms), day_volume, bid, ask, ...}. Integer fields are sint64 in Yahoo's schema;
    if the time only makes sense as a plain varint, every integer is read that way."""
    out, ints, i = {}, {}, 0
    while i < len(b):
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i)
            if f in F_INT:
                ints[F_INT[f]] = v
        elif wt == 1:
            if f in (32, 33):
                pass
            i += 8
        elif wt == 2:
            ln, i = _varint(b, i)
            if f == 1:
                out["id"] = b[i:i + ln].decode("utf-8", "replace")
            i += ln
        elif wt == 5:
            if f in F_FLOAT:
                out[F_FLOAT[f]] = struct.unpack("<f", b[i:i + 4])[0]
            i += 4
        else:
            break
    zz = lambda v: (v >> 1) ^ -(v & 1)
    t = ints.get("time")
    plain = t is not None and not (1e12 < zz(t) < 1e13) and 1e12 < t < 1e13
    for k, v in ints.items():
        out[k] = v if plain or k == "market_hours" else zz(v)
    return out


def parse_message(msg) -> dict | None:
    """Text frame -> decoded PricingData. Version 2 wraps the base64 in JSON; version 1 sends bare base64."""
    try:
        if isinstance(msg, bytes):
            msg = msg.decode()
        msg = msg.strip()
        if msg.startswith("{"):
            j = json.loads(msg)
            msg = j.get("message") or ""
            if not msg:
                return None
        return decode_pricing(base64.b64decode(msg + "=" * (-len(msg) % 4)))
    except Exception:
        return None


class Stream:
    URL = "wss://streamer.finance.yahoo.com/?version=2"

    def __init__(self, syms: list[str], on_quote, on_status):
        self.syms, self.on_quote, self.on_status = syms, on_quote, on_status
        self.ws = None
        self.stop = False
        self.last_msg = 0.0
        self.connected = False

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="yahoo-stream").start()

    def close(self):
        self.stop = True
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass

    def _loop(self):
        delay = 3
        while not self.stop:
            self.ws = websocket.WebSocketApp(self.URL, header={"User-Agent": UA["User-Agent"], "Origin": "https://finance.yahoo.com"},
                                             on_open=self._open, on_message=self._msg,
                                             on_error=lambda ws, e: log.warning("Yahoo stream error: %s", e),
                                             on_close=lambda ws, *a: setattr(self, "connected", False))
            self.ws.run_forever(ping_interval=20, ping_timeout=10)
            self.connected = False
            if self.stop:
                break
            time.sleep(delay)
            delay = min(delay * 2, 60)

    def _open(self, ws):
        self.connected = True
        ws.send(json.dumps({"subscribe": self.syms}))
        self.on_status("Yahoo price stream connected")

    def _msg(self, ws, data):
        q = parse_message(data)
        if q and q.get("id") and q.get("price"):
            self.last_msg = time.time()
            try:
                self.on_quote(q)
            except Exception:
                log.exception("US quote handler")


def market_state(now: dt.datetime | None = None) -> str:
    """'pre', 'open' or 'closed' for the regular NYSE/Nasdaq session (holidays show as open with no ticks)."""
    now = (now or dt.datetime.now(ET)).astimezone(ET)
    if now.weekday() >= 5:
        return "closed"
    m = now.hour * 60 + now.minute - 570
    return "open" if 0 <= m < 390 else "pre" if -150 <= m < 0 else "closed"


def isfinite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)
