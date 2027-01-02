"""Strategy builder: payoff, Greeks and chance of profit for a basket of option, future and stock legs, which may be on
different underlyings (say a Nifty put spread hedged with Reliance futures). Training and analysis only: nothing here
places an order.

How several underlyings share one chart: the x axis is the move of the reference underlying (the first leg's, or the
one picked). Every other underlying moves by its beta to the reference times that move; beta comes from a year of
daily closes in the history database when both are there (1.0 otherwise) and can be changed on the screen. With
exactly two underlyings there is also a grid of independent moves of each. The chance of profit is a Monte Carlo of
correlated lognormal moves to the first expiry, each underlying at its own volatility (the legs' implied volatility, or
history), with the correlations from the same daily closes.

Prices: Black-Scholes with a flat rate (index and stock options in India are European); implied volatility is solved
from each option's price. Futures move one for one with their underlying (the basis is kept as a ratio)."""
from __future__ import annotations

import datetime as dt
import re
import json
import logging
import math
import threading
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np

log = logging.getLogger("optbuild")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
RATE = 0.065                     # flat rate for pricing (about the Indian T-bill yield)
CLOSE = dt.time(15, 30)
YEAR = 365.0
MAX_LEGS = 30
IDX_SPOT = {"NIFTY": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank", "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
            "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT", "NIFTYNXT50": "NSE_INDEX|Nifty Next 50", "SENSEX": "BSE_INDEX|SENSEX",
            "BANKEX": "BSE_INDEX|BANKEX", "SENSEX50": "BSE_INDEX|SNSX50"}


# ---------- Black-Scholes ----------
try:                                      # scipy comes with vectorbt; the math.erf loop is the slow fallback
    from scipy.special import ndtr as _ndtr
except ImportError:                       # pragma: no cover
    _verf = np.vectorize(math.erf, otypes=[float])

    def _ndtr(x):
        return 0.5 * (1.0 + _verf(np.asarray(x, float) / math.sqrt(2.0)))


def _ncdf(x):
    return _ndtr(np.asarray(x, float))


def _npdf(x):
    x = np.asarray(x, float)
    return np.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def bs(S, K, T, sig, opt, r=RATE):
    """Price of a European call ('CE') or put ('PE'); S may be an array. T in years; at T<=0 the payoff."""
    S = np.asarray(S, float)
    if T <= 1e-9 or sig <= 1e-6:
        return np.maximum(S - K, 0.0) if opt == "CE" else np.maximum(K - S, 0.0)
    st = sig * math.sqrt(T)
    d1 = (np.log(np.maximum(S, 1e-9) / K) + (r + 0.5 * sig * sig) * T) / st
    d2 = d1 - st
    disc = K * math.exp(-r * T)
    if opt == "CE":
        return S * _ncdf(d1) - disc * _ncdf(d2)
    return disc * _ncdf(-d2) - S * _ncdf(-d1)


def greeks(S, K, T, sig, opt, r=RATE) -> dict:
    """Per one unit: delta, gamma, theta per calendar day, vega per 1 point of IV."""
    if T <= 1e-9 or sig <= 1e-6 or S <= 0:
        itm = (S > K) if opt == "CE" else (S < K)
        return {"delta": (1.0 if opt == "CE" else -1.0) if itm else 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    st = sig * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / st
    d2 = d1 - st
    pdf = float(_npdf(d1))
    nd1, nd2 = float(_ncdf(d1)), float(_ncdf(d2))
    disc = K * math.exp(-r * T)
    if opt == "CE":
        delta = nd1
        theta = -S * pdf * sig / (2 * math.sqrt(T)) - r * disc * nd2
    else:
        delta = nd1 - 1
        theta = -S * pdf * sig / (2 * math.sqrt(T)) + r * disc * (1 - nd2)
    return {"delta": delta, "gamma": pdf / (S * st), "theta": theta / YEAR, "vega": S * pdf * math.sqrt(T) / 100}


def implied_vol(price, S, K, T, opt, r=RATE) -> float | None:
    """Volatility that gives this price, by bisection; None when the price is below intrinsic value or has no time."""
    if not price or price <= 0 or S <= 0 or K <= 0 or T <= 1e-6:
        return None
    lo, hi = 1e-3, 5.0
    fwd_k = K * math.exp(-r * T)
    intrinsic = max(0.0, S - fwd_k) if opt == "CE" else max(0.0, fwd_k - S)
    if price < intrinsic - 1e-6:
        return None
    if float(bs(S, K, T, hi, opt, r)) < price:
        return None
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if float(bs(S, K, T, mid, opt, r)) > price:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-5:
            break
    return 0.5 * (lo + hi)


# ---------- time ----------
def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def years_to(expiry: str, at: dt.datetime) -> float:
    """Years from `at` to 15:30 IST on the expiry date."""
    e = dt.datetime.combine(dt.date.fromisoformat(expiry), CLOSE, IST)
    return max(0.0, (e - at).total_seconds() / 86400 / YEAR)


def target_time(target: str | None, first_exp: str | None) -> dt.datetime:
    """The date to value the strategy at: an ISO date (15:30 IST that day), 'now', or the first expiry by default."""
    n = now_ist()
    if target and target != "expiry":
        if target == "now":
            return n
        try:
            t = dt.datetime.combine(dt.date.fromisoformat(target), CLOSE, IST)
            return max(t, n)
        except ValueError:
            pass
    return dt.datetime.combine(dt.date.fromisoformat(first_exp), CLOSE, IST) if first_exp else n


# ---------- market data ----------
class Market:
    """Underlying spot keys, expiries and strikes from the instrument list; live prices and option chains from Upstox."""

    def __init__(self, instr, rest_fn, hist=None):
        self.instr = instr
        self.rest_fn = rest_fn
        self.hist = hist
        self.cache: dict = {}
        self.lock = threading.Lock()

    def _cached(self, k, ttl, fn):
        with self.lock:
            v = self.cache.get(k)
            if v and time.time() - v[0] < ttl:
                return v[1]
        val = fn()
        with self.lock:
            self.cache[k] = (time.time(), val)
            if len(self.cache) > 300:
                for kk in sorted(self.cache, key=lambda x: self.cache[x][0])[:100]:
                    self.cache.pop(kk, None)
        return val

    def rows(self) -> list[tuple]:
        self.instr.ensure()
        return self.instr.rows if self.instr.state == "ready" else []

    def spot_key(self, und: str) -> str | None:
        if und.upper() in IDX_SPOT:
            return IDX_SPOT[und.upper()]
        for r in self.rows():
            if r[1] == "stock" and r[0].upper() == und.upper():
                return r[2]
        for r in self.rows():
            if r[1] == "index" and (r[0].upper() == und.upper() or r[4].upper() == und.upper()):
                return r[2]
        return None

    def underlyings(self) -> list[dict]:
        """Every underlying that has listed options, with its option lot size; indices first."""
        def build():
            seen: dict[str, dict] = {}
            for r in self.rows():
                if r[1] == "option" and r[4]:
                    if r[3] == "BSE" and r[4].upper() not in IDX_SPOT:
                        continue                   # BSE stock options: thin; the NSE contract is the one to trade
                    s = seen.setdefault(r[4], {"und": r[4], "lot": r[8], "exch": r[3], "index": r[4].upper() in IDX_SPOT,
                                               "name": r[9], "fut": False})
                    s["lot"] = s["lot"] or r[8]
            for r in self.rows():
                if r[1] == "future" and r[4] in seen:
                    seen[r[4]]["fut"] = True
            order = ["NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY", "BANKEX", "NIFTYNXT50", "SENSEX50"]
            return sorted(seen.values(), key=lambda d: (not d["index"], order.index(d["und"].upper()) if d["und"].upper() in order else 99, d["und"]))
        return self._cached(("unds", self.instr.day), 3600, build) if self.rows() else []

    def expiries(self, und: str) -> list[str]:
        ex = sorted({r[5] for r in self.rows() if r[1] == "option" and r[4].upper() == und.upper()})
        return [dt.datetime.fromtimestamp(e / 1000, IST).date().isoformat() for e in ex]

    def futures(self, und: str) -> list[dict]:
        out = [r for r in self.rows() if r[1] == "future" and r[4].upper() == und.upper()]
        out.sort(key=lambda r: r[5])
        return [self._item(r) for r in out]

    @staticmethod
    def _item(r) -> dict:
        return {"label": r[0], "kind": r[1], "key": r[2], "exch": r[3], "und": r[4], "lot": r[8] or 1,
                "expiry": dt.datetime.fromtimestamp(r[5] / 1000, IST).date().isoformat() if r[5] else None,
                "strike": r[6] or None, "opt": r[7] or None}

    def strikes(self, und: str, expiry: str) -> list[dict]:
        """[{strike, CE: item, PE: item}] from the instrument list (no prices; works without the Upstox login)."""
        by: dict[float, dict] = {}
        for r in self.rows():
            if r[1] == "option" and r[4].upper() == und.upper() and dt.datetime.fromtimestamp(r[5] / 1000, IST).date().isoformat() == expiry:
                by.setdefault(r[6], {"strike": r[6]})[r[7]] = self._item(r)
        return [by[k] for k in sorted(by)]

    def ltp(self, keys: list[str]) -> dict[str, float]:
        """Last prices by instrument key (only what Upstox returns; empty without the login)."""
        rest = self.rest_fn()
        keys = [k for k in dict.fromkeys(keys) if k]
        if not rest or not keys:
            return {}
        out: dict[str, float] = {}
        todo = []
        for k in keys:
            v = self.cache.get(("ltp", k))
            if v and time.time() - v[0] < 3:
                out[k] = v[1]
            else:
                todo.append(k)
        for i in range(0, len(todo), 400):
            part = todo[i:i + 400]
            try:
                j = rest.get("/v2/market-quote/ltp?instrument_key=" + ",".join(quote(k, safe="") for k in part))
            except Exception as e:
                log.warning("ltp: %s", e)
                continue
            for v in (j.get("data") or {}).values():
                k, p = v.get("instrument_token"), v.get("last_price")
                if k and p:
                    out[k] = float(p)
                    with self.lock:
                        self.cache[("ltp", k)] = (time.time(), float(p))
        return out

    def chain(self, und: str, expiry: str) -> dict:
        """Option chain rows with prices, IV and OI from Upstox when logged in; strikes only otherwise."""
        base = self.strikes(und, expiry)
        lot = next((s[o]["lot"] for s in base for o in ("CE", "PE") if o in s), 1)
        skey = self.spot_key(und)
        out = {"und": und, "expiry": expiry, "lot": lot, "spot_key": skey, "spot": None, "rows": [], "live": False, "note": ""}
        rest = self.rest_fn()
        live: dict[float, dict] = {}
        if rest and skey:
            def fetch():
                return rest.get(f"/v2/option/chain?instrument_key={quote(skey, safe='')}&expiry_date={expiry}")
            try:
                j = self._cached(("chain", und, expiry), 4, fetch)
                for d in j.get("data") or []:
                    out["spot"] = d.get("underlying_spot_price") or out["spot"]
                    row = {}
                    for side, o in (("call_options", "CE"), ("put_options", "PE")):
                        x = d.get(side) or {}
                        md, g = x.get("market_data") or {}, x.get("option_greeks") or {}
                        row[o] = {"ltp": md.get("ltp"), "oi": md.get("oi"), "prev_oi": md.get("prev_oi"), "vol": md.get("volume"),
                                  "bid": md.get("bid_price"), "ask": md.get("ask_price"), "close": md.get("close_price"),
                                  "iv": g.get("iv"), "delta": g.get("delta")}
                    live[float(d.get("strike_price") or 0)] = row
                out["live"] = bool(live)
            except Exception as e:
                log.warning("chain %s %s: %s", und, expiry, e)
                out["note"] = f"Live prices unavailable: {str(e)[:120]}"
        elif not rest:
            out["note"] = "Log in with Upstox for live prices; strikes come from the instrument list"
        if out["spot"] is None and rest and skey:
            out["spot"] = self.ltp([skey]).get(skey)
        for s in base:
            r = {"strike": s["strike"]}
            for o in ("CE", "PE"):
                if o in s:
                    r[o] = dict(s[o], **(live.get(s["strike"], {}).get(o) or {}))
            out["rows"].append(r)
        return out

    # ---------- history: volatility, beta and correlation ----------
    def _hist_sym(self, und: str) -> str:
        return und.upper()

    def returns(self, und: str, days: int = 260) -> dict[str, float]:
        if not self.hist:
            return {}
        def get():
            since = (dt.date.today() - dt.timedelta(days=int(days * 1.5))).isoformat()
            try:
                rows = self.hist.rows("nse", "day", self._hist_sym(und), since=since, adjust=True)
            except Exception:
                rows = []
            out, prev = {}, None
            for r in rows[-days - 1:]:
                c = float(r[4])
                if prev and prev > 0 and c > 0:
                    out[str(r[0])[:10]] = math.log(c / prev)
                prev = c
            return out
        return self._cached(("ret", und.upper()), 3600, get)

    def stats(self, unds: list[str]) -> dict:
        """Historical volatility of each, and beta and correlation of each pair, from common trading days."""
        rets = {u: self.returns(u) for u in unds}
        vol = {u: (float(np.std(list(r.values()))) * math.sqrt(252) if len(r) > 40 else None) for u, r in rets.items()}
        corr, beta = {}, {}
        for a in unds:
            for b in unds:
                if a == b:
                    continue
                days = sorted(set(rets[a]) & set(rets[b]))
                if len(days) < 40:
                    continue
                x = np.array([rets[b][d] for d in days])
                y = np.array([rets[a][d] for d in days])
                c = float(np.corrcoef(x, y)[0, 1])
                corr[f"{a}|{b}"] = c
                beta[f"{a}|{b}"] = float(np.cov(y, x)[0, 1] / max(np.var(x, ddof=1), 1e-12))    # a's move per 1 of b's
        return {"vol": vol, "corr": corr, "beta": beta, "days": {u: len(r) for u, r in rets.items()}}


# ---------- the strategy ----------
def _num(v, d=None):
    try:
        f = float(v)
        return f if math.isfinite(f) else d
    except (TypeError, ValueError):
        return d


def clean_legs(raw: list) -> list[dict]:
    legs = []
    for x in (raw or [])[:MAX_LEGS]:
        if not isinstance(x, dict) or x.get("off"):
            continue
        kind = x.get("kind") if x.get("kind") in ("option", "future", "stock") else None
        und = str(x.get("und") or "").upper()[:30]
        qty = _num(x.get("qty"), 0)
        if not kind or not und or not qty:
            continue
        leg = {"key": str(x.get("key") or "")[:80], "label": str(x.get("label") or "")[:60], "kind": kind, "und": und,
               "side": 1 if str(x.get("side", "B")).upper().startswith("B") else -1, "qty": abs(qty),
               "entry": _num(x.get("entry")), "ltp": _num(x.get("ltp")), "iv": _num(x.get("iv")), "lot": _num(x.get("lot"), 1)}
        if kind == "option":
            leg["opt"] = "CE" if str(x.get("opt", "")).upper() in ("CE", "C", "CALL") else "PE"
            leg["strike"] = _num(x.get("strike"))
            leg["expiry"] = str(x.get("expiry") or "")[:10]
            if not leg["strike"] or not leg["expiry"]:
                continue
        elif kind == "future":
            leg["expiry"] = str(x.get("expiry") or "")[:10] or None
        legs.append(leg)
    return legs


def analyze(body: dict, stats: dict | None = None) -> dict:
    """body: legs, spots {und: price}, ref (underlying of the x axis), betas {und: beta to ref}, vols {und: annual vol},
    target ('expiry', 'now' or a date), iv_shift (points added to every IV), range (± % of the axis), corr {a|b: rho}."""
    legs = clean_legs(body.get("legs"))
    if not legs:
        return {"ok": False, "error": "Add at least one leg"}
    spots = {str(k).upper(): _num(v) for k, v in (body.get("spots") or {}).items()}
    unds = list(dict.fromkeys(l["und"] for l in legs))
    for u in unds:                                            # a missing spot: from a stock leg, a future, or a strike
        if not spots.get(u):
            st_ = next((l["ltp"] or l["entry"] for l in legs if l["und"] == u and l["kind"] == "stock" and (l["ltp"] or l["entry"])), None)
            fu = next((l["ltp"] or l["entry"] for l in legs if l["und"] == u and l["kind"] == "future" and (l["ltp"] or l["entry"])), None)
            ks = [l["strike"] for l in legs if l["und"] == u and l["kind"] == "option"]
            spots[u] = st_ or fu or (float(np.median(ks)) if ks else None)
    if any(not spots.get(u) for u in unds):
        return {"ok": False, "error": "Give the price of " + ", ".join(u for u in unds if not spots.get(u))}
    ref = str(body.get("ref") or unds[0]).upper()
    ref = ref if ref in unds else unds[0]
    stats = stats or {}
    betas = {}
    for u in unds:
        b = _num((body.get("betas") or {}).get(u))
        betas[u] = 1.0 if u == ref else (b if b is not None else stats.get("beta", {}).get(f"{u}|{ref}", 1.0))
    shift = (_num(body.get("iv_shift"), 0) or 0) / 100
    rng = min(max(_num(body.get("range"), 0) or 0, 1), 60) / 100
    n = now_ist()
    opt_exps = sorted({l["expiry"] for l in legs if l["kind"] == "option"} | {l["expiry"] for l in legs if l["kind"] == "future" and l["expiry"]})
    first = opt_exps[0] if opt_exps else None
    tgt = target_time(str(body.get("target") or "expiry"), first)
    warn = []

    # per-leg implied volatility, Greeks and today's value
    out_legs = []
    for l in legs:
        S = spots[l["und"]]
        units = l["qty"] * l["side"]
        price = l["ltp"] if l["ltp"] is not None else l["entry"]
        if l["entry"] is None:
            l["entry"] = price
        if l["entry"] is None:
            warn.append(f"{l['label'] or l['und']}: no price; counted at 0")
            l["entry"] = 0.0
        g = {"delta": 1.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
        if l["kind"] == "option":
            T = years_to(l["expiry"], n)
            iv = l["iv"] / 100 if l["iv"] else implied_vol(price, S, l["strike"], T, l["opt"]) if price else None
            if iv is None:
                iv = (stats.get("vol", {}) or {}).get(l["und"]) or 0.18
                if T > 0:
                    warn.append(f"{l['label'] or l['und']}: implied volatility could not be solved from its price; {iv * 100:.0f}% used")
            l["sig"] = max(0.01, iv + shift)
            l["sig0"] = iv
            g = greeks(S, l["strike"], T, l["sig0"], l["opt"])
        elif l["kind"] == "future":
            l["basis"] = (price / S) if price else 1.0
        if price is None:
            price = l["entry"]
        pnl_now = (price - l["entry"]) * units
        out_legs.append({"label": l["label"], "und": l["und"], "kind": l["kind"], "side": "B" if l["side"] > 0 else "S", "qty": l["qty"],
                         "entry": l["entry"], "price": price, "pnl": round(pnl_now, 2), "iv": round(l.get("sig0", 0) * 100, 2) if l["kind"] == "option" else None,
                         "delta": round(g["delta"] * units, 3), "gamma": round(g["gamma"] * units, 5), "theta": round(g["theta"] * units, 2),
                         "vega": round(g["vega"] * units, 2), "expiry": l.get("expiry"), "strike": l.get("strike"), "opt": l.get("opt")})

    def value(l, S, at: dt.datetime):
        """Value of one unit of the leg at underlying price S (array) at time `at`."""
        if l["kind"] == "stock":
            return S
        if l["kind"] == "future":
            if l.get("expiry") and years_to(l["expiry"], at) <= 0:
                return S
            return S * l["basis"]
        return bs(S, l["strike"], years_to(l["expiry"], at), l["sig"], l["opt"])

    def pnl(moves: dict[str, np.ndarray], at: dt.datetime) -> np.ndarray:
        tot = 0.0
        for l in legs:
            S = spots[l["und"]] * (1 + moves[l["und"]])
            tot = tot + (np.asarray(value(l, S, at), float) - l["entry"]) * l["qty"] * l["side"]
        return np.asarray(tot, float)

    xs = np.linspace(-rng, rng, 241)
    mv = {u: np.maximum(betas[u] * xs, -0.99) for u in unds}
    at_exp = target_time("expiry", first)
    y_exp = pnl(mv, at_exp)
    y_tgt = pnl(mv, tgt)
    y_now = pnl(mv, n)

    # the ends: prices cannot fall below zero, so the far-down value is finite and counts in the max/min; going up,
    # a slope that is still rising (or falling) far beyond the range means unlimited profit (or loss)
    def at(move):
        return float(pnl({u: np.maximum(np.array([betas[u] * move]), -0.99) for u in unds}, at_exp)[0])
    far_up = max(3 * rng, 0.5)
    up_slope = at(far_up * 1.5) - at(far_up)
    floor = at(-0.99 / max(1.0, max(abs(b) for b in betas.values())))
    neg_beta = any(b < 0 for b in betas.values())
    dn_slope = at(-far_up * 1.5) - at(-far_up) if neg_beta else 0.0
    tol = 1e-6 * max(1.0, float(np.max(np.abs(y_exp))))
    max_p = max(float(np.max(y_exp)), floor if not neg_beta else -1e300)
    max_l = min(float(np.min(y_exp)), floor if not neg_beta else 1e300)
    unl_p = up_slope > tol or dn_slope > tol
    unl_l = up_slope < -tol or dn_slope < -tol
    be = []
    for i in range(len(xs) - 1):
        a, b = y_exp[i], y_exp[i + 1]
        if a == 0 or (a < 0) != (b < 0):
            x = xs[i] if a == b else xs[i] + (xs[i + 1] - xs[i]) * (-a) / (b - a)
            be.append(round(float(x) * 100, 2))
    be = sorted(set(be))

    # Greeks of the whole basket: delta per underlying (units), and in ₹ per 1% move of the reference
    tot = {k: sum(x[k] for x in out_legs) for k in ("theta", "vega", "pnl")}
    d_und: dict[str, float] = {}
    g_und: dict[str, float] = {}
    for x in out_legs:
        d_und[x["und"]] = d_und.get(x["und"], 0) + x["delta"]
        g_und[x["und"]] = g_und.get(x["und"], 0) + x["gamma"]
    d_rs = sum(d_und[u] * spots[u] * 0.01 * betas[u] for u in unds)
    premium = -sum(l["entry"] * l["qty"] * l["side"] for l in legs if l["kind"] == "option")

    # chance of profit at the first expiry: correlated lognormal moves
    pop, sig1, vol_pct = None, {}, {}
    if first:
        Tf = years_to(first, n)
        vols = {}
        for u in unds:
            v = _num((body.get("vols") or {}).get(u))
            if v:
                vols[u] = v / 100
                continue
            ivs = [l["sig0"] for l in legs if l["und"] == u and l["kind"] == "option" and l.get("sig0")]
            vols[u] = float(np.median(ivs)) if ivs else (stats.get("vol", {}) or {}).get(u) or 0.2
        k = len(unds)
        C = np.eye(k)
        for i, a in enumerate(unds):
            for j, b in enumerate(unds):
                if i != j:
                    c = _num((body.get("corr") or {}).get(f"{a}|{b}")) or (stats.get("corr", {}) or {}).get(f"{a}|{b}")
                    C[i, j] = max(-0.99, min(0.99, c if c is not None else 0.6))
        C = (C + C.T) / 2
        w, V = np.linalg.eigh(C)
        L = V @ np.diag(np.sqrt(np.maximum(w, 1e-9)))
        rnd = np.random.default_rng(7).standard_normal((20000, k)) @ L.T
        mc = {}
        for i, u in enumerate(unds):
            s = vols[u] * math.sqrt(max(Tf, 1e-6))
            mc[u] = np.exp(-0.5 * s * s + s * rnd[:, i]) - 1
            sig1[u] = round(vols[u] * math.sqrt(max(Tf, 1e-6)) * 100, 2)
            vol_pct[u] = round(vols[u] * 100, 2)
        sim = pnl(mc, at_exp)
        pop = round(float(np.mean(sim > 0)) * 100, 1)
        ev = round(float(np.mean(sim)), 0)
    else:
        ev = None

    grid = None
    if len(unds) == 2:                                        # independent moves of the two underlyings at the target date
        a, b = unds
        g = np.linspace(-rng, rng, 13)
        A, B = np.meshgrid(g, g, indexing="ij")
        z = pnl({a: np.maximum(A, -0.99), b: np.maximum(B, -0.99)}, tgt)
        grid = {"a": a, "b": b, "moves": [round(float(v) * 100, 2) for v in g], "pnl": np.round(z, 0).tolist()}

    prices = {u: (spots[u] * (1 + mv[u])).round(2).tolist() for u in unds}
    return {"ok": True, "ref": ref, "unds": unds, "spots": spots, "betas": betas, "x": (xs * 100).round(3).tolist(), "prices": prices,
            "expiry_pnl": np.round(y_exp, 2).tolist(), "target_pnl": np.round(y_tgt, 2).tolist(), "now_pnl": np.round(y_now, 2).tolist(),
            "first_expiry": first, "target": tgt.date().isoformat(), "legs": out_legs,
            "summary": {"max_profit": None if unl_p else round(max_p, 0), "max_loss": None if unl_l else round(max_l, 0),
                        "max_profit_in_range": round(max_p, 0), "max_loss_in_range": round(max_l, 0),
                        "unlimited_profit": unl_p, "unlimited_loss": unl_l, "breakevens_pct": be,
                        "breakevens": {u: [round(spots[u] * (1 + betas[u] * x / 100), 2) for x in be] for u in unds},
                        "premium": round(premium, 2), "pnl_now": round(tot["pnl"], 2), "pop": pop, "ev": ev, "sigma_pct": sig1, "vol_pct": vol_pct,
                        "delta": {u: round(v, 2) for u, v in d_und.items()}, "gamma": {u: round(v, 4) for u, v in g_und.items()},
                        "delta_rs_1pct": round(d_rs, 0), "theta": round(tot["theta"], 0), "vega": round(tot["vega"], 0),
                        "reward_risk": round(max_p / -max_l, 2) if (not unl_p and not unl_l and max_l < 0 and max_p > 0) else None},
            "grid": grid, "warnings": warn}


# ---------- ready-made shapes ----------
TEMPLATES = {
    "long_call": ("Long call", [("B", "CE", 0)]), "long_put": ("Long put", [("B", "PE", 0)]),
    "short_straddle": ("Short straddle", [("S", "CE", 0), ("S", "PE", 0)]), "long_straddle": ("Long straddle", [("B", "CE", 0), ("B", "PE", 0)]),
    "short_strangle": ("Short strangle", [("S", "CE", 2), ("S", "PE", -2)]), "long_strangle": ("Long strangle", [("B", "CE", 2), ("B", "PE", -2)]),
    "bull_call": ("Bull call spread", [("B", "CE", 0), ("S", "CE", 2)]), "bear_put": ("Bear put spread", [("B", "PE", 0), ("S", "PE", -2)]),
    "bull_put": ("Bull put spread (credit)", [("S", "PE", 0), ("B", "PE", -2)]), "bear_call": ("Bear call spread (credit)", [("S", "CE", 0), ("B", "CE", 2)]),
    "iron_condor": ("Iron condor", [("S", "CE", 2), ("B", "CE", 4), ("S", "PE", -2), ("B", "PE", -4)]),
    "iron_fly": ("Iron butterfly", [("S", "CE", 0), ("S", "PE", 0), ("B", "CE", 3), ("B", "PE", -3)]),
    "call_fly": ("Call butterfly", [("B", "CE", -2), ("S", "CE", 0), ("S", "CE", 0), ("B", "CE", 2)]),
    "call_ratio": ("Call ratio spread 1x2", [("B", "CE", 0), ("S", "CE", 2), ("S", "CE", 2)]),
    "put_ratio": ("Put ratio spread 1x2", [("B", "PE", 0), ("S", "PE", -2), ("S", "PE", -2)]),
    "jade_lizard": ("Jade lizard", [("S", "PE", -2), ("S", "CE", 2), ("B", "CE", 4)]),
}


def template(chain: dict, name: str, width: int = 1, lots: int = 1) -> list[dict]:
    """Legs of a ready-made shape on a chain, strikes counted in steps from the one nearest the spot."""
    if name not in TEMPLATES:
        raise ValueError("unknown template")
    rows = [r for r in chain["rows"] if "CE" in r and "PE" in r]
    if not rows:
        raise ValueError("no strikes for this expiry")
    ks = [r["strike"] for r in rows]
    spot = chain.get("spot") or ks[len(ks) // 2]
    atm = min(range(len(ks)), key=lambda i: abs(ks[i] - spot))
    legs = []
    for side, opt, step in TEMPLATES[name][1]:
        i = max(0, min(len(rows) - 1, atm + step * max(1, width)))
        it = rows[i][opt]
        legs.append({"key": it["key"], "label": it["label"], "kind": "option", "und": chain["und"], "opt": opt, "strike": it["strike"],
                     "expiry": it["expiry"], "side": side, "lots": lots, "lot": it.get("lot") or chain.get("lot") or 1,
                     "ltp": it.get("ltp"), "iv": it.get("iv")})
    return legs


# ---------- saved strategies (shared by every device that logs in) ----------
class Saved:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()

    def all(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return []

    def put(self, item: dict) -> list[dict]:
        name = str(item.get("name") or "").strip()[:60]
        if not name:
            raise ValueError("Give the strategy a name")
        legs = [l for l in (item.get("legs") or [])[:MAX_LEGS] if isinstance(l, dict)]
        if not legs:
            raise ValueError("Nothing to save: add legs first")
        keep = ("key", "label", "kind", "und", "opt", "strike", "expiry", "side", "lots", "lot", "qty", "entry", "iv", "off")
        rec = {"name": name, "saved": now_ist().isoformat(timespec="seconds"), "note": str(item.get("note") or "")[:300],
               "legs": [{k: l.get(k) for k in keep if k in l} for l in legs],
               "settings": {k: item.get("settings", {}).get(k) for k in ("ref", "betas", "range", "iv_shift", "spots") if isinstance(item.get("settings"), dict)}}
        with self.lock:
            cur = [x for x in self.all() if x.get("name") != name]
            cur.insert(0, rec)
            cur = cur[:200]
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur))
            tmp.replace(self.path)
        return cur

    def delete(self, name: str) -> list[dict]:
        with self.lock:
            cur = [x for x in self.all() if x.get("name") != name]
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur))
            tmp.replace(self.path)
        return cur


# ---------- replay: how the strategy would have done if entered on a past date ----------
def replay_tf(frm: dt.date, today: dt.date, timed: bool = False) -> str:
    days = (today - frm).days
    if timed:                                      # entering at a clock time needs intraday bars
        return "1m" if days <= 3 else "5m" if days <= 10 else "15m" if days <= 27 else "1h"
    return "5m" if days <= 1 else "15m" if days <= 10 else "1h" if days <= 80 else "day"


def replay(body: dict, get_candles, spot_key) -> dict:
    """Real Upstox candles for each leg's own contract since `from`; P&L of the legs bought/sold at that day's first price.
    get_candles(key, tf, frm, to) -> (rows [[t,o,h,l,c,v]], src); spot_key(und) -> instrument key."""
    legs = [l for l in clean_legs(body.get("legs")) if l["key"]]
    if not legs:
        return {"ok": False, "error": "Add at least one leg (option, future or stock) first"}
    today = now_ist().date()
    try:
        frm = dt.date.fromisoformat(str(body.get("from", ""))[:10])
    except ValueError:
        return {"ok": False, "error": "Pick the date you would have entered on"}
    if frm > today:
        return {"ok": False, "error": "Pick today or an earlier date"}
    if (today - frm).days > 400:
        return {"ok": False, "error": "Pick a date within the last 400 days"}
    at = str(body.get("at", "open"))
    at_close = at == "close"
    hhmm = None
    if at == "time":
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(body.get("time", "")).strip())
        if not m or not (dt.time(9, 15) <= dt.time(int(m.group(1)) % 24, int(m.group(2)) % 60) <= dt.time(15, 29)):
            return {"ok": False, "error": "Pick an entry time between 09:15 and 15:29"}
        hhmm = f"{int(m.group(1)):02d}:{m.group(2)}"
    tf = replay_tf(frm, today, bool(hhmm))
    notes, series = [], []
    for l in legs:
        try:
            rows, _ = get_candles(l["key"], tf, frm, today)
        except PermissionError:
            raise
        except Exception as e:
            return {"ok": False, "error": f"{l['label'] or l['key']}: {str(e)[:150]}"}
        rows = [r for r in rows if r[0][:10] >= frm.isoformat()]
        if not rows:
            return {"ok": False, "error": f"Upstox has no prices for {l['label'] or l['key']} since {frm.isoformat()}. "
                                          + ("The market may not have opened yet today, or it is a holiday." if frm == today else
                                             "Weekly options are usually listed only a few weeks before expiry; pick a later date.")}
        series.append(rows)
    # all legs entered together, at the first bar where every leg was trading
    start = max(s[0][0] for s in series)
    if start[:10] > frm.isoformat():
        late = [l["label"] for l, s in zip(legs, series) if s[0][0] == start]
        notes.append(f"Entered on {start[:10]}, the first day all legs were trading ({', '.join(late[:3])} started then).")
    if hhmm:                                        # the first bar at or after that time on the entry day, for every leg
        day = start[:10]
        want = f"{day} {hhmm}"
        try:
            start = max(next(r[0] for r in s if r[0] >= want and r[0][:10] == day) for s in series)
        except StopIteration:
            return {"ok": False, "error": f"No prices at or after {hhmm} on {day} for every leg; pick an earlier time"}
        if start > want:
            notes.append(f"Entered at {start[11:16]}, the first bar at or after {hhmm} with a price for every leg ({tf} bars).")
    elif at_close and len(start) > 10:              # intraday bars: enter at that day's last bar
        day = start[:10]
        start = max(max((r[0] for r in s if r[0][:10] == day), default=start) for s in series)
    times = sorted({r[0] for s in series for r in s if r[0] >= start})
    out_legs, cols = [], []
    for l, s in zip(legs, series):
        i0 = next(i for i, r in enumerate(s) if r[0] >= start)
        first = s[i0]
        entry = first[4] if at_close else (first[1] or first[4])
        by = {r[0]: r[4] for r in s[i0:]}
        col, last = [], entry
        for t in times:
            last = by.get(t, last)
            col.append(last)
        cols.append(col)
        mult = l["side"] * l["qty"]
        out_legs.append({"label": l["label"] or l["key"], "side": "B" if l["side"] > 0 else "S", "qty": l["qty"], "kind": l["kind"],
                         "entry": round(entry, 2), "last": round(col[-1], 2), "pnl": round(mult * (col[-1] - entry), 2),
                         "high": round(max(col), 2), "low": round(min(col), 2)})
    pnl = [round(sum(l["side"] * l["qty"] * (c[i] - ol["entry"]) for l, c, ol in zip(legs, cols, out_legs)), 2) for i in range(len(times))]
    premium = round(-sum(l["side"] * l["qty"] * ol["entry"] for l, ol in zip(legs, out_legs) if l["kind"] == "option"), 2)
    unds = {}
    for u in dict.fromkeys(l["und"] for l in legs):
        k = spot_key(u)
        if not k:
            continue
        try:
            rows, _ = get_candles(k, tf, frm, today)
        except Exception as e:
            notes.append(f"No {u} prices: {str(e)[:80]}")
            continue
        after = [r for r in rows if r[0] >= start]
        if not after:
            continue
        base = after[0][4] if at_close else (after[0][1] or after[0][4])
        by, last, col = {r[0]: r[4] for r in after}, base, []
        for t in times:
            last = by.get(t, last)
            col.append(round((last / base - 1) * 100, 2) if base else None)
        unds[u] = {"pct": col, "start": round(base, 2) if base else None, "last": round(last, 2) if last else None}
    peak, dd = -1e18, 0.0
    for v in pnl:
        peak = max(peak, v)
        dd = min(dd, v - peak)
    ib, iw = max(range(len(pnl)), key=pnl.__getitem__), min(range(len(pnl)), key=pnl.__getitem__)
    expired = [l["label"] for l in legs if l.get("expiry") and l["expiry"] < today.isoformat()]
    if expired:
        notes.append("Expired legs are valued at their last traded price: " + ", ".join(expired[:3]))
    return {"ok": True, "tf": tf, "start": start, "times": times, "pnl": pnl, "legs": out_legs, "unds": unds, "notes": notes,
            "summary": {"pnl_now": pnl[-1], "best": pnl[ib], "best_at": times[ib], "worst": pnl[iw], "worst_at": times[iw],
                        "max_dd": round(dd, 2), "premium": premium, "bars": len(times), "at": "close" if at_close else f"time {hhmm}" if hhmm else "open"}}


def pivot_levels(h: float, l: float, c: float) -> dict:
    """Classic floor pivots and the central pivot range (CPR) from a session's high, low and close."""
    p = (h + l + c) / 3
    bc = (h + l) / 2
    tc = 2 * p - bc
    bc, tc = min(bc, tc), max(bc, tc)
    r = lambda x: round(x, 2)
    return {"P": r(p), "TC": r(tc), "BC": r(bc), "R1": r(2 * p - l), "S1": r(2 * p - h), "R2": r(p + h - l), "S2": r(p - (h - l)),
            "R3": r(h + 2 * (p - l)), "S3": r(l - 2 * (h - p)), "H": r(h), "L": r(l), "C": r(c)}


# ---------- strategy chart: the combined price of the legs over time ----------
CHART_RANGES = {"1d": ("3m", 7), "5d": ("15m", 8), "1m": ("1h", 32), "3m": ("day", 95), "1y": ("day", 370)}


def strategy_chart(body: dict, get_candles, spot_key, futures=None) -> dict:
    """Combined price of the legs (sells add, buys subtract, weighted by quantity; e.g. a short straddle shows CE + PE)
    and the strategy's ₹ value over time, from each contract's real Upstox candles. "1d" is the latest session and the
    one before it (for the pivots of the combined price). Underlyings come with OHLC and volume (an index has none, so
    its near-month future's volume is used; futures(und) -> [{key, label}, ...])."""
    legs = [l for l in clean_legs(body.get("legs")) if l["key"]]
    if not legs:
        return {"ok": False, "error": "Add at least one leg first"}
    rng = str(body.get("range", "1d"))
    tf, back = CHART_RANGES.get(rng, CHART_RANGES["1d"])
    today = now_ist().date()
    frm = today - dt.timedelta(days=back)
    series = []
    for l in legs:
        try:
            rows, _ = get_candles(l["key"], tf, frm, today)
        except PermissionError:
            raise
        except Exception as e:
            return {"ok": False, "error": f"{l['label'] or l['key']}: {str(e)[:150]}"}
        if not rows:
            return {"ok": False, "error": f"Upstox has no prices for {l['label'] or l['key']} in this range"}
        series.append(rows)
    start = max(s[0][0] for s in series)                      # from when every leg was trading
    if rng == "1d":                                           # the latest session and the one before it
        sess = sorted({r[0][:10] for s in series for r in s})
        start = max(start, sess[-2] if len(sess) > 1 else sess[-1])
    times = sorted({r[0] for s in series for r in s if r[0] >= start})
    if not times:
        return {"ok": False, "error": "No common prices for these legs in this range"}
    # weights by quantity (lots x lot size), so legs on instruments with different lot sizes count as they do in money:
    # combined price x unit_qty = net premium in ₹, and its change x unit_qty = the P&L
    any_opt = any(l["kind"] == "option" for l in legs)
    inc = [l["kind"] == "option" or not any_opt for l in legs]          # futures and stocks have no premium: left out beside options
    unit_qty = min(l["qty"] for l, k in zip(legs, inc) if k)
    w = [l["side"] * -1 * (l["qty"] / unit_qty) for l in legs]          # credit positive: sells add, buys subtract
    cols = []
    for s in series:
        by = {r[0]: r[4] for r in s}
        prior = [r[4] for r in s if r[0] < times[0]]
        last, col = (prior[-1] if prior else None), []
        for t in times:
            last = by.get(t, last)
            col.append(last)
        cols.append(col)
    combo, value = [], []
    for i in range(len(times)):
        if any(c[i] is None for c, k in zip(cols, inc) if k):
            combo.append(None); value.append(None); continue
        combo.append(round(sum(wi * c[i] for wi, c, k in zip(w, cols, inc) if k), 2))
        value.append(round(-sum(l["side"] * l["qty"] * c[i] for l, c, k in zip(legs, cols, inc) if k), 2))   # ₹, credit positive
    i0 = next((i for i, t in enumerate(times) if t[:10] == times[-1][:10]), 0) if rng == "1d" else 0   # figures count from here
    vals = [v for v in combo[i0:] if v is not None]
    credit = vals[-1] >= 0 if vals else True
    unds, ohlc, vol_src = {}, {}, {}
    for u in dict.fromkeys(l["und"] for l in legs):
        k = spot_key(u)
        if not k:
            continue
        try:
            rows, _ = get_candles(k, tf, frm, today)
        except Exception:
            continue
        by, last, col = {r[0]: r[4] for r in rows}, None, []
        prior = [r[4] for r in rows if r[0] < times[0]]
        last = prior[-1] if prior else None
        for t in times:
            last = by.get(t, last)
            col.append(last)
        unds[u] = col
        bar = {r[0]: r for r in rows}
        vol, vsrc = {r[0]: r[5] for r in rows if r[5]}, (u if any(r[5] for r in rows) else None)
        if not vsrc and futures:                  # an index: the near-month future's volume
            try:
                fs = [f for f in futures(u) if f.get("expiry") and f["expiry"] >= today.isoformat()]
                if fs:
                    frows, _ = get_candles(fs[0]["key"], tf, frm, today)
                    vol, vsrc = {r[0]: r[5] for r in frows}, fs[0].get("label") or "future"
            except Exception as e:
                log.info("volume %s: %s", u, e)
        ohlc[u] = [[round(bar[t][1], 2), round(bar[t][2], 2), round(bar[t][3], 2), round(bar[t][4], 2), vol.get(t)] if t in bar else None for t in times]
        vol_src[u] = vsrc
    pivots = {}
    if tf != "day":                               # floor pivots and CPR for each session, from the session before it
        days = sorted({t[:10] for t in times})
        for u in unds:
            try:
                drows, _ = get_candles(spot_key(u), "day", dt.date.fromisoformat(days[0]) - dt.timedelta(days=12), today)
            except Exception:
                continue
            pu = {}
            for d in days:
                prev = [r for r in drows if r[0][:10] < d]
                if prev:
                    pu[d] = pivot_levels(prev[-1][2], prev[-1][3], prev[-1][4]) | {"from": prev[-1][0][:10]}
            if pu:
                pivots[u] = pu
    first = next((v for v in combo[i0:] if v is not None), None)
    def short(l):
        if l["kind"] == "option":
            try:
                e = dt.date.fromisoformat(l["expiry"]).strftime("%d %b")
            except ValueError:
                e = l["expiry"]
            return f"{l['und']} {l['strike']:g} {l['opt']} {e}"
        return f"{l['und']} {'FUT' if l['kind'] == 'future' else 'stock'}"
    leg_out = []
    for l, c, wi in zip(legs, cols, w):
        v = [x for x in c[i0:] if x is not None]
        leg_out.append({"name": short(l), "label": l["label"], "kind": l["kind"], "in_combo": l["kind"] == "option" or not any_opt, "side": "B" if l["side"] > 0 else "S",
                        "weight": round(abs(wi), 4), "lots": round(l["qty"] / max(l["lot"], 1), 2), "lot": l["lot"], "qty": l["qty"], "prices": [round(x, 2) if x is not None else None for x in c],
                        "now": round(v[-1], 2) if v else None, "first": round(v[0], 2) if v else None,
                        "high": round(max(v), 2) if v else None, "low": round(min(v), 2) if v else None})
    return {"ok": True, "tf": tf, "range": rng, "pivots": pivots, "ohlc": ohlc, "vol_src": vol_src, "times": times, "combo": combo, "value": value, "unds": unds, "legs": leg_out,
            "weights": [round(abs(x), 4) for x in w], "unit_qty": unit_qty, "credit": credit,
            "summary": {"now": vals[-1] if vals else None, "open": first, "high": max(vals) if vals else None,
                        "low": min(vals) if vals else None, "change": round(vals[-1] - first, 2) if vals and first is not None else None,
                        "last_time": times[-1], "first_time": times[i0], "from_index": i0}}
