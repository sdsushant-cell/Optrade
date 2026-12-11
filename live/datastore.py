"""Price history kept on the data volume, so studies and screens need not ask Upstox or Yahoo again.

Layout: DATA_DIR/history/<market>/<interval>/<SYMBOL>.csv.gz, with columns time,open,high,low,close,volume
(market nse or us; interval day, 60m or 15m; times are exchange-local: IST for NSE, New York for US; day rows carry the date).
An index.json beside them lists rows, first and last time and size per file.

NSE (Upstox v3 historical candles; prices are not adjusted for splits or bonuses):
  day  from 2000, one decade per request, newest first until a request comes back empty
  15m  from January 2022 (Upstox's limit), one month per request
  60m  built from the 15-minute candles (hours 09:15, 10:15, ... as Upstox draws them), no extra requests
US (Yahoo chart API; daily prices split and dividend adjusted):
  day  the whole history; 60m the last 730 days; 15m the last 60 days (Yahoo's limits), topped up on each run
Every run is incremental: a file already present is only extended from its last candle (the last stored candle is fetched again,
since it may have been an unfinished one). A job remembers where it was and resumes after a restart or the next Upstox login.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import json
import logging
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

log = logging.getLogger("datastore")

INTERVALS = {"day": "Daily", "60m": "1 hour", "15m": "15 minutes"}
MARKETS = {"nse": "NSE", "us": "US"}
NSE_15M_FROM = dt.date(2022, 1, 1)
NSE_DAY_FROM = dt.date(2000, 1, 1)
MIN_FREE = 200 * 1024 * 1024          # stop writing when the volume has less than this free


class Busy(RuntimeError):
    pass


def read_rows(path: Path) -> list[list]:
    if not path.exists():
        return []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        r = csv.reader(f)
        next(r, None)
        return [[t, float(o), float(h), float(l), float(c), float(v)] for t, o, h, l, c, v in r]


def write_rows(path: Path, rows: list[list]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", newline="", compresslevel=6) as f:
        w = csv.writer(f)
        w.writerow(["time", "open", "high", "low", "close", "volume"])
        for t, o, h, l, c, v in rows:
            w.writerow([t, _n(o), _n(h), _n(l), _n(c), int(v or 0)])
    tmp.replace(path)


def _n(x):
    return f"{x:.4f}".rstrip("0").rstrip(".") if isinstance(x, float) else x


def merge(old: list[list], new: list[list]) -> list[list]:
    d = {r[0]: r for r in old}
    d.update({r[0]: r for r in new})
    return [d[k] for k in sorted(d)]


def hours_from_15m(rows: list[list]) -> list[list]:
    """60-minute candles from 15-minute ones, each hour starting at 09:15 IST (09:15-10:14, ..., 15:15-15:29)."""
    out, cur, key = [], None, None
    for t, o, h, l, c, v in rows:
        d, hm = t[:10], t[11:16]
        mins = int(hm[:2]) * 60 + int(hm[3:5]) - 555
        if mins < 0:
            continue
        k = f"{d} {(555 + mins // 60 * 60) // 60:02d}:{(555 + mins // 60 * 60) % 60:02d}"
        if k != key:
            if cur:
                out.append(cur)
            key, cur = k, [k, o, h, l, c, v]
        else:
            cur[2], cur[3], cur[4], cur[5] = max(cur[2], h), min(cur[3], l), c, cur[5] + v
    if cur:
        out.append(cur)
    return out


class Store:
    def __init__(self, data: Path):
        self.root = data / "history"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.ipath = self.root / "index.json"
        try:
            self.index = json.loads(self.ipath.read_text()) if self.ipath.exists() else {}
        except ValueError:
            self.index = {}

    def path(self, market: str, interval: str, sym: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_.&^" else "_" for ch in sym)
        return self.root / market / interval / f"{safe}.csv.gz"

    def rows(self, market: str, interval: str, sym: str) -> list[list]:
        return read_rows(self.path(market, interval, sym))

    def put(self, market: str, interval: str, sym: str, rows: list[list]):
        if not rows:
            return
        if shutil.disk_usage(self.root).free < MIN_FREE:
            raise Busy("The data volume is almost full; stopped")
        p = self.path(market, interval, sym)
        write_rows(p, rows)
        with self.lock:
            self.index.setdefault(market, {}).setdefault(interval, {})[sym] = {
                "rows": len(rows), "from": rows[0][0], "to": rows[-1][0], "bytes": p.stat().st_size,
                "updated": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}

    def save_index(self):
        with self.lock:
            tmp = self.ipath.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.index))
            tmp.replace(self.ipath)

    def coverage(self) -> list[dict]:
        out = []
        with self.lock:
            for m, by in self.index.items():
                for iv, files in by.items():
                    if not files:
                        continue
                    v = list(files.values())
                    out.append({"market": m, "interval": iv, "files": len(v), "rows": sum(x["rows"] for x in v),
                                "from": min(x["from"] for x in v), "to": max(x["to"] for x in v), "bytes": sum(x["bytes"] for x in v)})
        return sorted(out, key=lambda x: (x["market"], ["day", "60m", "15m"].index(x["interval"]) if x["interval"] in ("day", "60m", "15m") else 9))

    def files(self, market: str, interval: str) -> list[dict]:
        with self.lock:
            return [{"sym": k, **v} for k, v in sorted((self.index.get(market) or {}).get(interval, {}).items())]

    def disk(self) -> dict:
        u = shutil.disk_usage(self.root)
        used = sum(f.stat().st_size for f in self.root.rglob("*.csv.gz"))
        return {"total": u.total, "free": u.free, "history": used}


class Downloader:
    """One download job at a time, on its own thread, resumable."""

    def __init__(self, store: Store, data: Path):
        self.store = store
        self.jpath = store.root / "job.json"
        self.rest = None
        self.busy = lambda: False                 # True while another part of the app is loading history from Upstox
        self.nse_universes: dict = {}             # name -> callable returning [{sym, key, name}]
        self.us_universe = lambda: []
        self.thread = None
        self.stop_flag = threading.Event()
        self.gap = 0.9                            # seconds between Upstox requests (Upstox allows about 2,000 per 30 min); grows on 429
        self.job = self._load_job()
        if self.job.get("state") == "running":
            self.job["state"] = "waiting"
            self.job["note"] = "Will resume after the Upstox login" if self.job.get("market") == "nse" else "Will resume shortly"

    def _load_job(self) -> dict:
        try:
            return json.loads(self.jpath.read_text()) if self.jpath.exists() else {}
        except ValueError:
            return {}

    def _save_job(self):
        tmp = self.jpath.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.job))
        tmp.replace(self.jpath)

    # ---------- control ----------
    def attach(self, rest):
        """Called on each Upstox login with the day's REST client: resumes an NSE job that was cut off."""
        self.rest = rest
        if self.job.get("state") == "waiting":
            self._spawn()

    def resume_us(self):
        if self.job.get("state") == "waiting" and self.job.get("market") == "us":
            self._spawn()

    def start(self, market: str, universe: str, intervals: list[str]) -> dict:
        if self.thread and self.thread.is_alive():
            raise Busy("A download is already running; stop it first")
        if market not in MARKETS:
            raise ValueError("market must be nse or us")
        ivs = [i for i in ("day", "60m", "15m") if i in intervals]
        if not ivs:
            raise ValueError("Pick at least one interval")
        if market == "nse":
            if not self.rest:
                raise Busy("Log in to Upstox first (the NSE download uses the Upstox API)")
            if universe not in self.nse_universes:
                raise ValueError(f"universe must be one of {', '.join(self.nse_universes)}")
            syms = self.nse_universes[universe]()
        else:
            syms = self.us_universe()
        if not syms:
            raise Busy("The stock list is not available yet; try again in a minute")
        self.job = {"market": market, "universe": universe, "intervals": ivs, "syms": syms, "i": 0, "state": "running",
                    "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "requests": 0, "rows": 0, "errors": [], "note": "",
                    "current": "", "eta_min": None}
        self._save_job()
        self._spawn()
        return self.status()

    def stop(self):
        self.stop_flag.set()
        if self.job.get("state") in ("running", "waiting"):
            self.job["state"] = "stopped"
            self.job["note"] = "Stopped by you; Start again to continue where it left off"
            self._save_job()

    def _spawn(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_flag.clear()
        self.job["state"] = "running"
        self.thread = threading.Thread(target=self._run, daemon=True, name="history")
        self.thread.start()

    def status(self) -> dict:
        j = {k: v for k, v in self.job.items() if k != "syms"}
        j["total"] = len(self.job.get("syms") or [])
        return {"job": j, "coverage": self.store.coverage(), "disk": self.store.disk(), "upstox": bool(self.rest),
                "universes": list(self.nse_universes), "intervals": INTERVALS}

    # ---------- the job ----------
    def _run(self):
        j = self.job
        t0, done0 = time.time(), j["i"]
        try:
            if not j.get("syms"):                       # a job queued from outside the app names only its universe
                j["syms"] = self.nse_universes[j.get("universe", "nifty500")]() if j["market"] == "nse" else self.us_universe()
                j.setdefault("i", 0)
                self._save_job()
            syms = j["syms"]
            while j["i"] < len(syms):
                if self.stop_flag.is_set():
                    return
                u = syms[j["i"]]
                j["current"] = u["sym"]
                for iv in j["intervals"]:
                    if self.stop_flag.is_set():
                        return
                    try:
                        n = self._one(j["market"], iv, u)
                        j["rows"] += n
                    except PermissionError:
                        raise
                    except Busy:
                        raise
                    except Exception as e:
                        log.warning("history %s %s %s: %s", j["market"], u["sym"], iv, e)
                        j["errors"] = (j["errors"] + [f"{u['sym']} {iv}: {str(e)[:160]}"])[-50:]
                j["i"] += 1
                rate = (j["i"] - done0) / max(time.time() - t0, 1)
                j["eta_min"] = round((len(syms) - j["i"]) / rate / 60) if rate > 0 else None
                if j["i"] % 10 == 0:
                    self.store.save_index()
                    self._save_job()
            j["state"] = "done"
            j["note"] = f"Finished {dt.datetime.now():%Y-%m-%d %H:%M}"
            j["current"] = ""
        except PermissionError:
            j["state"] = "waiting"
            j["note"] = "Upstox token expired; resumes after the next Upstox login"
            self.rest = None
        except Busy as e:
            j["state"] = "stopped"
            j["note"] = str(e)
        except Exception as e:
            log.exception("history job")
            j["state"] = "failed"
            j["note"] = str(e)[:300]
        finally:
            self.store.save_index()
            self._save_job()

    def _one(self, market: str, iv: str, u: dict) -> int:
        old = self.store.rows(market, iv, u["sym"])
        if market == "nse":
            if iv == "60m":
                base = self.store.rows("nse", "15m", u["sym"])
                if not base:
                    base = merge([], self._nse_15m(u, []))
                    self.store.put("nse", "15m", u["sym"], base)
                rows = hours_from_15m(base)
                self.store.put("nse", "60m", u["sym"], rows)
                return max(0, len(rows) - len(old))
            new = self._nse_day(u, old) if iv == "day" else self._nse_15m(u, old)
            rows = merge(old, new)
        else:
            new, replace = self._us(u, iv, old)
            rows = new if replace else merge(old, new)
        self.store.put(market, iv, u["sym"], rows)
        if market == "nse" and iv == "15m" and "60m" not in self.job.get("intervals", []):
            self.store.put("nse", "60m", u["sym"], hours_from_15m(rows))     # keep the hourly file in step for free
        return max(0, len(rows) - len(old))

    # ---------- Upstox ----------
    def _get(self, path: str) -> list:
        while self.busy():
            if self.stop_flag.wait(5):
                return []
        for attempt in range(6):
            if self.stop_flag.is_set():
                return []
            time.sleep(self.gap)
            if not self.rest:
                raise PermissionError("no Upstox session")
            try:
                j = self.rest.get(path)
                self.job["requests"] = self.job.get("requests", 0) + 1
                return (j.get("data") or {}).get("candles") or []
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if code == 429:
                    self.gap = min(self.gap * 1.5, 5.0)
                    self.job["note"] = f"Upstox asked to slow down; now {self.gap:.1f}s between requests"
                    self.stop_flag.wait(30 * (attempt + 1))
                    continue
                if code in (400, 404):
                    return []                       # e.g. a range before the stock existed
                raise
            except requests.RequestException:
                self.stop_flag.wait(5 * (attempt + 1))
        raise RuntimeError("Upstox did not answer after several tries")

    def _nse_day(self, u: dict, old: list[list]) -> list[list]:
        key = quote(u["key"], safe="")
        today = dt.date.today()
        start = dt.date.fromisoformat(old[-1][0][:10]) if old else NSE_DAY_FROM
        out, to = [], today
        while to >= start:
            frm = max(start, dt.date(to.year - 10, to.month, min(to.day, 28)) + dt.timedelta(days=1))
            c = self._get(f"/v3/historical-candle/{key}/days/1/{to.isoformat()}/{frm.isoformat()}")
            if not c:
                break
            out += [[ts[:10], float(o), float(h), float(l), float(cl), float(v or 0)] for ts, o, h, l, cl, v, *_ in c]
            to = frm - dt.timedelta(days=1)
        return sorted(out)

    def _nse_15m(self, u: dict, old: list[list]) -> list[list]:
        key = quote(u["key"], safe="")
        today = dt.date.today()
        start = dt.date.fromisoformat(old[-1][0][:10]) if old else NSE_15M_FROM
        out, to, empty = [], today, 0
        while to >= start:
            frm = max(start, to - dt.timedelta(days=27))       # Upstox serves at most a month of 15-minute candles per request
            c = self._get(f"/v3/historical-candle/{key}/minutes/15/{to.isoformat()}/{frm.isoformat()}")
            if not c:
                empty += 1
                if empty >= 2:
                    break                           # two empty months in a row: before the listing, stop going back
            else:
                empty = 0
                out += [[ts[:10] + " " + ts[11:16], float(o), float(h), float(l), float(cl), float(v or 0)] for ts, o, h, l, cl, v, *_ in c]
            to = frm - dt.timedelta(days=1)
            if self.stop_flag.is_set():
                break
        return sorted(out)

    # ---------- Yahoo ----------
    def _us(self, u: dict, iv: str, old: list[list]) -> list[list]:
        from usfeed import Refused, Yahoo
        if not hasattr(self, "yahoo"):
            self.yahoo = Yahoo()
        rng = {"day": "max", "60m": "730d", "15m": "60d"}[iv]
        if old and iv == "day":
            rng = "1y" if old[-1][0] >= (dt.date.today() - dt.timedelta(days=300)).isoformat() else "max"
        elif old and iv == "60m":
            rng = "60d" if old[-1][0] >= (dt.date.today() - dt.timedelta(days=50)).isoformat() else "730d"
        time.sleep(1.5)                              # gentle: Yahoo throttles quickly
        try:
            r = self.yahoo.chart(u["sym"], rng, {"day": "1d", "60m": "60m", "15m": "15m"}[iv])
        except Refused as e:
            raise Busy(f"{e}; try again later") from e
        self.job["requests"] = self.job.get("requests", 0) + 1
        ts = r.get("timestamp") or []
        q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
        adj = (((r.get("indicators") or {}).get("adjclose") or [{}])[0] or {}).get("adjclose") if iv == "day" else None
        from zoneinfo import ZoneInfo
        ny = ZoneInfo("America/New_York")
        out = []
        for i, t in enumerate(ts):
            o, h, l, c, v = (q.get(k, [None] * len(ts))[i] for k in ("open", "high", "low", "close", "volume"))
            if None in (o, h, l, c):
                continue
            w = dt.datetime.fromtimestamp(t, ny)
            if iv == "day":
                k = adj[i] / c if adj and adj[i] and c else 1.0
                out.append([w.date().isoformat(), o * k, h * k, l * k, c * k, float(v or 0)])
            else:
                if not (570 <= w.hour * 60 + w.minute < 960):
                    continue
                out.append([w.strftime("%Y-%m-%d %H:%M"), float(o), float(h), float(l), float(c), float(v or 0)])
        if iv == "day" and old and out:
            # adjusted prices shift when a split or dividend lands: if the overlap disagrees, take the whole history again
            ov = {r[0]: r[4] for r in out}
            for r in old[-30:]:
                if r[0] in ov and abs(ov[r[0]] / r[4] - 1) > 0.002:
                    self.job["note"] = f"{u['sym']}: adjusted prices changed, reloading its full history"
                    full = self._us_from(self.yahoo.chart(u["sym"], "max", "1d"), ny)
                    return (full, True) if full else (out, False)
        return out, False

    def _us_from(self, r, ny):
        ts = r.get("timestamp") or []
        q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
        a = (((r.get("indicators") or {}).get("adjclose") or [{}])[0] or {}).get("adjclose")
        out = []
        for i, t in enumerate(ts):
            o, h, l, c, v = (q.get(k, [None] * len(ts))[i] for k in ("open", "high", "low", "close", "volume"))
            if None in (o, h, l, c):
                continue
            k = a[i] / c if a and a[i] and c else 1.0
            out.append([dt.datetime.fromtimestamp(t, ny).date().isoformat(), o * k, h * k, l * k, c * k, float(v or 0)])
        return out


def csv_text(rows: list[list]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time", "open", "high", "low", "close", "volume"])
    for t, o, h, l, c, v in rows:
        w.writerow([t, _n(o), _n(h), _n(l), _n(c), int(v or 0)])
    return buf.getvalue()
