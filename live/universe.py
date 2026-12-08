"""Which underlyings to trade, and their option chains, from Upstox's instrument master.

Indices: Nifty 50, Nifty Bank (NSE) and Sensex (BSE).
Stocks:  the N most liquid F&O stocks, ranked each morning by near-month futures
         turnover (or open interest × price before the open), with a fixed fallback.
"""
from __future__ import annotations

import gzip
import io
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import ijson
import requests

log = logging.getLogger("universe")
URLS = {"NSE": "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
        "BSE": "https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz"}
INDEXES = {  # symbol: (spot instrument key, display name)
    "NIFTY": ("NSE_INDEX|Nifty 50", "Nifty 50"),
    "BANKNIFTY": ("NSE_INDEX|Nifty Bank", "Bank Nifty"),
    "SENSEX": ("BSE_INDEX|SENSEX", "Sensex"),
}
# Used only if ranking by live turnover fails. Liquid F&O names; any that are no longer in F&O are skipped.
FALLBACK_STOCKS = ["RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "AXISBANK", "KOTAKBANK", "LT", "ITC",
                   "BHARTIARTL", "BAJFINANCE", "HINDUNILVR", "MARUTI", "M&M", "SUNPHARMA", "TITAN", "ADANIENT", "ADANIPORTS", "TATASTEEL",
                   "JSWSTEEL", "HCLTECH", "WIPRO", "TECHM", "ULTRACEMCO", "NTPC", "POWERGRID", "ONGC", "COALINDIA", "BAJAJFINSV",
                   "HINDALCO", "INDUSINDBK", "BEL", "HAL", "TRENT", "DLF", "BANKBARODA", "PNB", "CANBK", "VEDL",
                   "TATAPOWER", "IRCTC", "ZOMATO", "ETERNAL", "LTIM", "DIVISLAB", "CIPLA", "DRREDDY", "EICHERMOT", "HEROMOTOCO",
                   "BAJAJ-AUTO", "ASIANPAINT", "NESTLEIND", "GRASIM", "SHRIRAMFIN", "CHOLAFIN", "BPCL", "IOC", "GAIL", "SAIL"]


@dataclass
class Underlying:
    sym: str
    name: str
    kind: str                  # "index" or "stock"
    spot_key: str
    exchange: str              # "NSE" or "BSE"
    lot: int = 0
    expiry_ms: int = 0
    chain: dict = field(default_factory=dict)   # (strike, "CE"/"PE") -> instrument_key
    fut_key: str | None = None
    fut_expiry: int = 0


def _rows(exchange: str):
    r = requests.get(URLS[exchange], timeout=120)
    r.raise_for_status()
    raw = r.content
    stream = gzip.GzipFile(fileobj=io.BytesIO(raw)) if raw[:2] == b"\x1f\x8b" else io.BytesIO(raw)
    yield from ijson.items(stream, "item", use_float=True)


def load_universe(now_ms: float | None = None) -> dict[str, Underlying]:
    """Every index and F&O stock with live options, nearest expiry chain and near-month future."""
    now_ms = now_ms or time.time() * 1000
    unds: dict[str, Underlying] = {}
    index_by_key = {v[0]: k for k, v in INDEXES.items()}
    opts: dict[str, list] = {}
    for exch, seg in (("NSE", "NSE_FO"), ("BSE", "BSE_FO")):
        for x in _rows(exch):
            if x.get("segment") != seg or x.get("instrument_type") not in ("CE", "PE", "FUT"):
                continue
            if (x.get("expiry") or 0) < now_ms:
                continue
            ukey = x.get("underlying_key") or ""
            if ukey in index_by_key:
                sym = index_by_key[ukey]
                kind = "index"
            elif x.get("underlying_type") == "EQUITY" and exch == "NSE":
                sym = x.get("underlying_symbol") or x.get("name") or ukey
                kind = "stock"
            else:
                continue
            u = unds.get(sym)
            if not u:
                u = unds[sym] = Underlying(sym, INDEXES[sym][1] if kind == "index" else sym, kind,
                                           INDEXES[sym][0] if kind == "index" else ukey, exch)
            if x["instrument_type"] == "FUT":
                if not u.fut_key or x["expiry"] < u.fut_expiry:
                    u.fut_key, u.fut_expiry = x["instrument_key"], x["expiry"]
            else:
                opts.setdefault(sym, []).append((x["expiry"], float(x["strike_price"]), x["instrument_type"], x["instrument_key"], int(x.get("lot_size") or 0)))
    for sym, rows in opts.items():
        u = unds[sym]
        u.expiry_ms = min(r[0] for r in rows)
        near = [r for r in rows if r[0] == u.expiry_ms]
        u.chain = {(r[1], r[2]): r[3] for r in near}
        u.lot = next((r[4] for r in near if r[4]), 0)
    return {s: u for s, u in unds.items() if u.chain and u.lot}


def rank_stocks(rest, unds: dict[str, Underlying], n: int) -> tuple[list[str], str]:
    """Top-n F&O stocks by near-month futures turnover today, or OI × price before the open."""
    stocks = {u.fut_key: s for s, u in unds.items() if u.kind == "stock" and u.fut_key}
    if n <= 0 or not stocks:
        return [], "none"
    try:
        keys = list(stocks)
        data = {}
        for i in range(0, len(keys), 450):
            j = rest.get("/v2/market-quote/quotes?instrument_key=" + ",".join(quote(k, safe="") for k in keys[i:i + 450]))
            data.update(j.get("data") or {})
        turnover, oi = {}, {}
        for q in data.values():
            s = stocks.get(q.get("instrument_token"))
            if not s:
                continue
            px = q.get("last_price") or 0
            turnover[s] = (q.get("volume") or 0) * px
            oi[s] = (q.get("oi") or 0) * px
        score, basis = (turnover, "today's futures turnover") if sum(turnover.values()) > 0 else (oi, "futures open interest × price")
        ranked = sorted(score, key=score.get, reverse=True)[:n]
        if len(ranked) >= min(n, 10):
            return ranked, basis
    except Exception as e:
        log.warning("ranking by liquidity failed, using the fallback list: %s", e)
    return [s for s in FALLBACK_STOCKS if s in unds][:n], "fixed fallback list"
