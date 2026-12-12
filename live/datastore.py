"""Price history kept on the data volume, so studies and screens need not ask Upstox or Yahoo again.

Kept in SQLite, DATA_DIR/history.db (WAL): table symbols (id, market nse|us, sym, name, Upstox key), table candles
(sid, iv 0=day 1=60m 2=15m, t = minutes since 1970 of the exchange-local clock: IST for NSE, New York for US; o/h/l/c as integers
of 1/10000; v), table coverage (rows and first/last candle per stock and interval) and a readable view candles_v:
  SELECT time, open, high, low, close, volume FROM candles_v WHERE market='nse' AND sym='RELIANCE' AND interval='day';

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
import io
import json
import logging
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

log = logging.getLogger("datastore")

INTERVALS = {"day": "Daily", "60m": "1 hour", "15m": "15 minutes"}
MARKETS = {"nse": "NSE", "us": "US"}
NSE_INDEX_SYMS = {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}
NSE_15M_FROM = dt.date(2022, 1, 1)
NSE_DAY_FROM = dt.date(2000, 1, 1)
MIN_FREE = 200 * 1024 * 1024          # stop writing when the volume has less than this free
IST = __import__("zoneinfo").ZoneInfo("Asia/Kolkata")
NY = __import__("zoneinfo").ZoneInfo("America/New_York")
CLOSE = {"nse": (IST, 15 * 60 + 45), "us": (NY, 16 * 60 + 15)}   # local time after which today's candles are final


def complete(market: str, rows: list[list], now: dt.datetime | None = None) -> list[list]:
    """Drop today's candles until the session has closed, so a half-formed candle is never stored as final."""
    tz, cut = CLOSE[market]
    n = (now or dt.datetime.now(tz)).astimezone(tz)
    if n.hour * 60 + n.minute >= cut and n.weekday() < 5:
        return rows
    today = n.date().isoformat()
    return [r for r in rows if r[0][:10] < today]


def clean(rows: list[list]) -> list[list]:
    """Keep only sane candles (positive prices, low <= open/close <= high), one per time, oldest first."""
    out = {}
    for r in rows:
        try:
            t, o, h, l, c, v = r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5] or 0)
        except (TypeError, ValueError, IndexError):
            continue
        if not (o > 0 and h > 0 and l > 0 and c > 0) or any(x != x for x in (o, h, l, c, v)):
            continue
        if l > h:
            h, l = l, h                                    # high and low swapped by the source
        h, l = max(h, o, c), min(l, o, c)                  # a feed glitch where open/close sits outside the range
        out[t] = [t, o, h, l, c, max(v, 0)]
    return [out[k] for k in sorted(out)]


# ---------- splits and bonus issues ----------
def ratio_label(r: float) -> str:
    """Shares before -> after: 2 -> '1→2' (a 1:1 bonus or a 2-for-1 split), 1.5 -> '2→3' (a 1:2 bonus), 10 -> '1→10'."""
    from fractions import Fraction
    f = Fraction(r).limit_denominator(20)
    return f"{f.denominator}→{f.numerator}"


def adjust_rows(rows: list[list], acts: list[tuple]) -> list[list]:
    """Divide prices before each ex-date by the ratio (cumulative), multiply volumes; acts newest first."""
    out, k, f = [], 0, 1.0
    for r in reversed(rows):
        while k < len(acts) and r[0][:10] < acts[k][0]:
            f *= acts[k][1]
            k += 1
        out.append(r if f == 1.0 else [r[0], r[1] / f, r[2] / f, r[3] / f, r[4] / f, r[5] * f])
    out.reverse()
    return out


# common split and bonus ratios (shares after / before): bonus 1:4, 1:3, 1:2, 2:3, 1:1, 3:2? (2.5), 2:1 ... splits 2, 5, 10
RATIOS = [1.1, 1.2, 1.25, 4 / 3, 1.5, 5 / 3, 2, 2.5, 3, 4, 5, 6, 8, 10, 20, 25, 50]


def gaps(rows: list[list]) -> list[tuple]:
    """(date, previous close / open) for each daily candle."""
    return [(b[0][:10], a[4] / b[1]) for a, b in zip(rows, rows[1:]) if b[1] > 0]


def confirm(rows: list[list], d: str, ratio: float, tol: float = 0.12) -> tuple[str, float] | None:
    """The trading day near d (within 4 sessions) whose overnight gap matches the ratio, if any."""
    g = gaps(rows)
    idx = next((i for i, (x, _) in enumerate(g) if x >= d), None)
    if idx is None:
        return None
    best = None
    for i in range(max(0, idx - 4), min(len(g), idx + 5)):
        x, v = g[i]
        err = abs(v / ratio - 1)
        if err < tol and (best is None or err < best[2]):
            best = (x, v, err)
    return (best[0], best[1]) if best else None


def detect(rows: list[list]) -> list[dict]:
    """Split-sized overnight drops in prices that the price itself does not undo: a gap of 1.45x or more (a fall of at least
    31%) within 3% of a usual ratio, with the close staying near the new level and no bounce back over the next 5 days."""
    out = []
    for i in range(1, len(rows)):
        pc, o, c = rows[i - 1][4], rows[i][1], rows[i][4]
        if o <= 0 or pc / o < 1.18:
            continue
        g = pc / o
        r = min(RATIOS, key=lambda x: abs(g / x - 1))
        sure = g >= 1.45
        if abs(g / r - 1) > (0.03 if sure else 0.025) or abs(pc / c / r - 1) > (0.2 if sure else 0.08):
            continue
        nxt = [x[4] for x in rows[i + 1:i + 6]]
        if nxt and max(nxt) > pc / r * (1.35 if sure else 1.12):
            continue
        out.append({"date": rows[i][0][:10], "ratio": r, "gap": round(g, 4), "source": "detected", "status": "applied" if sure else "possible",
                    "note": f"price gap {g:.3f}x on the day, matching {ratio_label(r)}" + ("" if sure else
                            "; a small bonus looks like a 20-25% fall, so this is not applied unless you check it (e.g. on the NSE site) and press Apply")})
    return out


def resolve(rows: list[list], yahoo: list[dict] | None, old: list[dict]) -> list[dict]:
    """This stock's events: Yahoo's (applied only where our own prices show the gap, moved to the gap's day), plus clear
    gaps Yahoo does not list. yahoo=None keeps the Yahoo events already stored."""
    ys = yahoo if yahoo is not None else [{"date": e["date"], "ratio": e["ratio"], "orig": e.get("note")} for e in old if e["source"] == "yahoo"]
    first, last = (rows[0][0][:10], rows[-1][0][:10]) if rows else ("9999", "0000")
    out = []
    for e in ys:
        d, r = e["date"], float(e["ratio"])
        if r <= 0 or abs(r - 1) < 1e-6:
            continue
        hit = confirm(rows, d, r)
        if hit:
            out.append({"date": hit[0], "ratio": r, "gap": round(hit[1], 4), "source": "yahoo", "status": "applied",
                        "note": f"Yahoo lists {ratio_label(r)} on {d}" + (f"; the price gap is on {hit[0]}" if hit[0] != d else "") + f"; gap {hit[1]:.3f}x"})
        else:
            why = "before this stock's price history" if d <= first else "after the latest candle" if d > last else "the prices show no matching gap"
            out.append({"date": d, "ratio": r, "gap": None, "source": "yahoo", "status": "unconfirmed",
                        "note": f"Yahoo lists {ratio_label(r)} on {d}; not applied: {why}"})
    near = {dt.date.fromisoformat(e["date"]) for e in out}
    for e in detect(rows):
        x = dt.date.fromisoformat(e["date"])
        if any(abs((x - y).days) <= 7 for y in near):
            continue
        out.append(e)
    seen = {}
    for e in out:                               # one event per date
        if e["date"] not in seen or seen[e["date"]]["status"] != "applied":
            seen[e["date"]] = e
    return sorted(seen.values(), key=lambda e: e["date"])


class Busy(RuntimeError):
    pass


IV_ID = {"day": 0, "60m": 1, "15m": 2}
SCALE = 10000                                  # prices are kept as integers of 1/10000: exact for NSE ticks, ample for US
EPOCH = dt.datetime(1970, 1, 1)


def t_int(t: str) -> int:
    """'2026-12-11' or '2026-12-11 09:15' (exchange-local wall clock) -> minutes since 1970-01-01 00:00 of that clock."""
    d = dt.datetime.strptime(t[:16], "%Y-%m-%d %H:%M") if len(t) > 10 else dt.datetime.strptime(t[:10], "%Y-%m-%d")
    return int((d - EPOCH).total_seconds() // 60)


def t_str(m: int, iv: str) -> str:
    d = EPOCH + dt.timedelta(minutes=m)
    return d.strftime("%Y-%m-%d") if iv == "day" else d.strftime("%Y-%m-%d %H:%M")


def _n(x):
    return f"{x:.4f}".rstrip("0").rstrip(".") if isinstance(x, float) else x


def hours_from_15m(rows: list[list]) -> list[list]:
    """60-minute candles from 15-minute ones, each hour starting at 09:15 IST (09:15-10:14, ..., 15:15-15:29)."""
    out, cur, key = [], None, None
    for t, o, h, l, c, v in rows:
        mins = int(t[11:13]) * 60 + int(t[14:16]) - 555
        if mins < 0:
            continue
        start = 555 + mins // 60 * 60
        k = f"{t[:10]} {start // 60:02d}:{start % 60:02d}"
        if k != key:
            if cur:
                out.append(cur)
            key, cur = k, [k, o, h, l, c, v]
        else:
            cur[2], cur[3], cur[4], cur[5] = max(cur[2], h), min(cur[3], l), c, cur[5] + v
    if cur:
        out.append(cur)
    return out


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS symbols(id INTEGER PRIMARY KEY, market TEXT NOT NULL, sym TEXT NOT NULL, name TEXT, key TEXT, UNIQUE(market, sym));
CREATE TABLE IF NOT EXISTS candles(sid INTEGER NOT NULL, iv INTEGER NOT NULL, t INTEGER NOT NULL,
    o INTEGER NOT NULL, h INTEGER NOT NULL, l INTEGER NOT NULL, c INTEGER NOT NULL, v INTEGER NOT NULL,
    PRIMARY KEY(sid, iv, t)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS coverage(sid INTEGER NOT NULL, iv INTEGER NOT NULL, rows INTEGER, t0 INTEGER, t1 INTEGER, updated TEXT,
    PRIMARY KEY(sid, iv));
CREATE TABLE IF NOT EXISTS actions(sid INTEGER NOT NULL, d TEXT NOT NULL, ratio REAL NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, gap REAL, note TEXT, user TEXT, found TEXT, PRIMARY KEY(sid, d));
CREATE VIEW IF NOT EXISTS candles_v AS
  SELECT s.market, s.sym, CASE c.iv WHEN 0 THEN 'day' WHEN 1 THEN '60m' ELSE '15m' END AS interval,
         CASE c.iv WHEN 0 THEN date(c.t * 60, 'unixepoch') ELSE strftime('%Y-%m-%d %H:%M', c.t * 60, 'unixepoch') END AS time,
         c.o / 10000.0 AS open, c.h / 10000.0 AS high, c.l / 10000.0 AS low, c.c / 10000.0 AS close, c.v AS volume
  FROM candles c JOIN symbols s ON s.id = c.sid;
"""


class Store:
    """Candles in SQLite (DATA_DIR/history.db): symbols, candles (integer minutes and prices x 10000), coverage per stock and
    interval, and a readable view candles_v (market, sym, interval, time, open, high, low, close, volume)."""

    def __init__(self, data: Path):
        self.root = data
        self.path = data / "history.db"
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.sids: dict[tuple, int] = {}
        self.acts: dict[int, list] = {}          # sid -> [(date, ratio)] applied, newest first (cache)
        self.version = 0                         # bumped whenever split/bonus adjustments change

    def sid(self, market: str, sym: str, name: str | None = None, key: str | None = None, create: bool = True) -> int | None:
        k = (market, sym)
        if k in self.sids:
            return self.sids[k]
        with self.lock:
            r = self.db.execute("SELECT id FROM symbols WHERE market=? AND sym=?", k).fetchone()
            if not r:
                if not create:
                    return None
                self.db.execute("INSERT INTO symbols(market, sym, name, key) VALUES(?,?,?,?)", (market, sym, name, key))
                self.db.commit()
                r = self.db.execute("SELECT id FROM symbols WHERE market=? AND sym=?", k).fetchone()
            self.sids[k] = r[0]
            return r[0]

    def rows(self, market: str, interval: str, sym: str, since: str | None = None, until: str | None = None,
             adjust: bool = False) -> list[list]:
        """[[time, open, high, low, close, volume], ...] oldest first; time 'YYYY-MM-DD' (day) or 'YYYY-MM-DD HH:MM'.
        adjust=True: NSE prices before each applied split/bonus divided by its ratio (volumes multiplied), so the whole
        history is in today's share terms. The stored candles are never changed."""
        out = self._rows(market, interval, sym, since, until)
        if adjust and market == "nse" and out:
            acts = self.applied(market, sym)
            if acts:
                out = adjust_rows(out, acts)
        return out

    def _rows(self, market: str, interval: str, sym: str, since: str | None = None, until: str | None = None) -> list[list]:
        sid = self.sid(market, sym, create=False)
        if sid is None:
            return []
        q, a = "SELECT t, o, h, l, c, v FROM candles WHERE sid=? AND iv=?", [sid, IV_ID[interval]]
        if since:
            q += " AND t>=?"
            a.append(t_int(since))
        if until:
            q += " AND t<=?"
            a.append(t_int(until))
        with self.lock:
            cur = self.db.execute(q + " ORDER BY t", a).fetchall()
        return [[t_str(t, interval), o / SCALE, h / SCALE, l / SCALE, c / SCALE, v] for t, o, h, l, c, v in cur]

    # ---------- splits and bonus issues ----------
    def applied(self, market: str, sym: str) -> list[tuple]:
        """[(ex-date, ratio)] in force for this stock, newest first."""
        sid = self.sid(market, sym, create=False)
        if sid is None:
            return []
        if sid not in self.acts:
            with self.lock:
                cur = self.db.execute("SELECT d, ratio FROM actions WHERE sid=? AND (user='apply' OR (user IS NULL AND status='applied')) "
                                      "ORDER BY d DESC", (sid,)).fetchall()
            self.acts[sid] = [(d, r) for d, r in cur]
        return self.acts[sid]

    def actions(self, market: str = "nse", sym: str | None = None) -> list[dict]:
        q = ("SELECT s.sym, s.name, a.d, a.ratio, a.source, a.status, a.gap, a.note, a.user, a.found FROM actions a JOIN symbols s ON s.id=a.sid "
             "WHERE s.market=?")
        args = [market]
        if sym:
            q += " AND s.sym=?"
            args.append(sym)
        with self.lock:
            cur = self.db.execute(q + " ORDER BY a.d DESC", args).fetchall()
        out = []
        for sy, nm, d, r, src, stt, gap, note, user, found in cur:
            on = user == "apply" or (user is None and stt == "applied")
            out.append({"sym": sy, "name": nm, "date": d, "ratio": r, "label": ratio_label(r), "source": src, "status": stt, "gap": gap,
                        "note": note, "user": user, "applied": on, "found": found})
        return out

    def set_actions(self, market: str, sym: str, events: list[dict]):
        """Replace this stock's found events (keeping any choice the user made for the same date)."""
        sid = self.sid(market, sym, create=False)
        if sid is None:
            return
        with self.lock:
            users = dict(self.db.execute("SELECT d, user FROM actions WHERE sid=? AND user IS NOT NULL", (sid,)).fetchall())
            before = self.db.execute("SELECT d, ratio, status FROM actions WHERE sid=? ORDER BY d", (sid,)).fetchall()
            self.db.execute("DELETE FROM actions WHERE sid=?", (sid,))
            now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            self.db.executemany("INSERT OR REPLACE INTO actions VALUES(?,?,?,?,?,?,?,?,?)",
                                [(sid, e["date"], float(e["ratio"]), e["source"], e["status"], e.get("gap"), e.get("note"), users.pop(e["date"], None),
                                  e.get("found") or now) for e in events])
            after = self.db.execute("SELECT d, ratio, status FROM actions WHERE sid=? ORDER BY d", (sid,)).fetchall()
            self.db.commit()
        self.acts.pop(sid, None)
        if before != after:
            self.version += 1

    def choose_action(self, market: str, sym: str, d: str, choice: str | None) -> bool:
        """The user's override for one event: 'apply', 'ignore' or None (back to automatic)."""
        sid = self.sid(market, sym, create=False)
        if sid is None or choice not in ("apply", "ignore", None):
            return False
        with self.lock:
            n = self.db.execute("UPDATE actions SET user=? WHERE sid=? AND d=?", (choice, sid, d)).rowcount
            self.db.commit()
        self.acts.pop(sid, None)
        self.version += 1
        return n > 0

    def _cov(self, market: str, interval: str, sym: str):
        sid = self.sid(market, sym, create=False)
        if sid is None:
            return None
        with self.lock:
            return self.db.execute("SELECT rows, t0, t1 FROM coverage WHERE sid=? AND iv=?", (sid, IV_ID[interval])).fetchone()

    def last(self, market: str, interval: str, sym: str) -> str | None:
        r = self._cov(market, interval, sym)
        return t_str(r[2], interval) if r and r[2] is not None else None

    def count(self, market: str, interval: str, sym: str) -> int:
        r = self._cov(market, interval, sym)
        return r[0] if r else 0

    def put(self, market: str, interval: str, sym: str, rows: list[list], replace: bool = False, name: str | None = None, key: str | None = None):
        """Insert or overwrite candles; replace=True first drops this stock's candles of this interval."""
        if not rows and not replace:
            return
        if shutil.disk_usage(self.root).free < MIN_FREE:
            raise Busy("The data volume is almost full; stopped")
        rows = clean(rows)
        if not rows and not replace:
            return
        sid, iv = self.sid(market, sym, name, key), IV_ID[interval]
        data = [(sid, iv, t_int(t), round(o * SCALE), round(h * SCALE), round(l * SCALE), round(c * SCALE), int(v or 0))
                for t, o, h, l, c, v in rows]
        with self.lock:
            if replace:
                self.db.execute("DELETE FROM candles WHERE sid=? AND iv=?", (sid, iv))
            self.db.executemany("INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?,?,?)", data)
            n, t0, t1 = self.db.execute("SELECT count(*), min(t), max(t) FROM candles WHERE sid=? AND iv=?", (sid, iv)).fetchone()
            self.db.execute("INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)", (sid, iv, n, t0, t1, dt.datetime.now().strftime("%Y-%m-%d %H:%M")))
            self.db.commit()

    def save_index(self):
        with self.lock:
            self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")

    def coverage(self) -> list[dict]:
        with self.lock:
            cur = self.db.execute("SELECT s.market, c.iv, count(*), sum(c.rows), min(c.t0), max(c.t1) FROM coverage c JOIN symbols s ON s.id=c.sid "
                                  "WHERE c.rows > 0 GROUP BY s.market, c.iv ORDER BY s.market, c.iv").fetchall()
        names = {v: k for k, v in IV_ID.items()}
        return [{"market": m, "interval": names[iv], "files": n, "rows": r, "from": t_str(a, names[iv]), "to": t_str(b, names[iv])}
                for m, iv, n, r, a, b in cur]

    def files(self, market: str, interval: str) -> list[dict]:
        with self.lock:
            cur = self.db.execute("SELECT s.sym, c.rows, c.t0, c.t1, c.updated FROM coverage c JOIN symbols s ON s.id=c.sid "
                                  "WHERE s.market=? AND c.iv=? AND c.rows > 0 ORDER BY s.sym", (market, IV_ID[interval])).fetchall()
        return [{"sym": s, "rows": r, "from": t_str(a, interval), "to": t_str(b, interval), "updated": u} for s, r, a, b, u in cur]

    def disk(self) -> dict:
        u = shutil.disk_usage(self.root)
        size = sum(p.stat().st_size for p in (self.path, Path(str(self.path) + "-wal")) if p.exists())
        return {"total": u.total, "free": u.free, "history": size}

    def check(self) -> dict:
        """SQLite's own integrity check, plus a count of any candle whose prices do not add up."""
        with self.lock:
            ok = self.db.execute("PRAGMA quick_check").fetchone()[0]
            bad = self.db.execute("SELECT count(*) FROM candles WHERE l > h OR o <= 0 OR c <= 0 OR l <= 0").fetchone()[0]
            cov = self.db.execute("SELECT count(*) FROM coverage c WHERE rows != (SELECT count(*) FROM candles x WHERE x.sid=c.sid AND x.iv=c.iv)").fetchone()[0]
        return {"integrity": ok, "bad_candles": bad, "coverage_mismatch": cov}

    def snapshot(self, dest: Path):
        """A consistent copy of the whole database (SQLite online backup), for download."""
        out = sqlite3.connect(dest)
        with self.lock:
            self.db.backup(out)
        out.close()


class Downloader:
    """One download job at a time, on its own thread, resumable."""

    def __init__(self, store: Store, data: Path):
        self.store = store
        self.jpath = store.root / "history_job.json"
        self.rest = None
        self.busy = lambda: False                 # True while another part of the app is loading history from Upstox
        self.nse_universes: dict = {}             # name -> callable returning [{sym, key, name}]
        self.us_universe = lambda: []
        self.thread = None
        self.stop_flag = threading.Event()
        self.gap = 0.9                            # seconds between Upstox requests (Upstox allows about 2,000 per 30 min); grows on 429
        self.spath = store.root / "history_settings.json"
        self.cfg = {"eod": True, "time": "18:30", "us": True, "last": {}}
        try:
            self.cfg.update(json.loads(self.spath.read_text()) if self.spath.exists() else {})
        except ValueError:
            pass
        self.apath = store.root / "actions_job.json"
        try:
            self.ajob = json.loads(self.apath.read_text()) if self.apath.exists() else {}
        except ValueError:
            self.ajob = {}
        if self.ajob.get("state") == "running":
            self.ajob["state"] = "paused"
        self.athread = None
        self.astop = threading.Event()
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

    # ---------- the daily end-of-day update ----------
    def save_settings(self, body: dict) -> dict:
        t = str(body.get("time", self.cfg["time"]))
        try:
            hh, mm = (int(x) for x in t.split(":"))
            assert 0 <= hh < 24 and 0 <= mm < 60
        except Exception:
            raise ValueError("time must be HH:MM")
        self.cfg.update({"eod": bool(body.get("eod", self.cfg["eod"])), "time": f"{hh:02d}:{mm:02d}", "us": bool(body.get("us", self.cfg["us"]))})
        self._save_cfg()
        return self.cfg

    def _save_cfg(self):
        tmp = self.spath.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg))
        tmp.replace(self.spath)

    def start_scheduler(self):
        threading.Thread(target=self._sched, daemon=True, name="history-eod").start()

    def _sched(self):
        while True:
            try:
                self.tick(dt.datetime.now(IST))
            except Exception:
                log.exception("history eod tick")
            time.sleep(60)

    def tick(self, now: dt.datetime):
        self._tick_downloads(now)
        self._tick_actions(now)

    def _tick_downloads(self, now: dt.datetime):
        """On weekdays after the set time (IST), bring NSE (then US) up to date once: daily, 15-minute and 1-hour candles.
        Waits while another download runs; the update itself only fetches what is missing, so it is quick once the history exists."""
        c = self.cfg
        if not c["eod"] or now.weekday() >= 5 or now.strftime("%H:%M") < c["time"]:
            return
        if self.thread and self.thread.is_alive():
            return
        today = now.date().isoformat()
        for market in ("nse", "us") if c["us"] else ("nse",):
            if (c["last"].get(market) or {}).get("date") == today:
                continue
            if market == "nse" and not self.rest:
                return                                          # needs today's Upstox login
            self.start(market, "nifty500", ["day", "60m", "15m"], kind="eod")
            return

    # ---------- splits and bonus issues ----------
    ACT_EVERY_DAYS = 7

    def _tick_actions(self, now: dt.datetime):
        """Once a week (any evening after 19:00 IST), or to finish a sweep Yahoo paused, look up every stock's splits."""
        a = self.ajob
        if now.strftime("%H:%M") < "19:00" or (self.athread and self.athread.is_alive()) or (self.thread and self.thread.is_alive()):
            return
        today = now.date().isoformat()
        if a.get("last_try") == today:
            return
        full = a.get("last_full")
        if a.get("state") in ("paused", "stopped") and a.get("syms") or not full or \
                (now.date() - dt.date.fromisoformat(full)).days >= self.ACT_EVERY_DAYS:
            self.actions_start(resume=a.get("state") in ("paused", "stopped") and bool(a.get("syms")), kind="auto")

    def nse_stocks(self) -> list[str]:
        with self.store.lock:
            cur = self.store.db.execute("SELECT s.sym FROM coverage c JOIN symbols s ON s.id=c.sid WHERE s.market='nse' AND c.iv=0 AND c.rows>0 "
                                        "ORDER BY s.sym").fetchall()
        return [r[0] for r in cur if r[0] not in NSE_INDEX_SYMS]

    def actions_start(self, resume: bool = False, kind: str = "manual") -> dict:
        if self.athread and self.athread.is_alive():
            raise Busy("The split and bonus lookup is already running")
        if not resume or not self.ajob.get("syms"):
            syms = self.nse_stocks()
            if not syms:
                raise Busy("No NSE daily candles in the database yet")
            keep = {k: self.ajob.get(k) for k in ("last_full",)}
            self.ajob = {**keep, "syms": syms, "i": 0, "found": 0, "errors": []}
        self.ajob.update({"state": "running", "kind": kind, "started": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M"), "note": "",
                          "last_try": dt.datetime.now(IST).date().isoformat()})
        self._save_ajob()
        self.astop.clear()
        self.athread = threading.Thread(target=self._actions_run, daemon=True, name="actions")
        self.athread.start()
        return self.actions_status()

    def actions_stop(self):
        self.astop.set()
        if self.ajob.get("state") == "running":
            self.ajob["state"] = "stopped"
            self.ajob["note"] = "Stopped by you; Start continues where it left off"
            self._save_ajob()

    def _save_ajob(self):
        tmp = self.apath.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.ajob))
        tmp.replace(self.apath)

    def actions_status(self) -> dict:
        j = {k: v for k, v in self.ajob.items() if k != "syms"}
        j["total"] = len(self.ajob.get("syms") or [])
        a = self.store.actions("nse")
        j["events"] = len(a)
        j["applied"] = sum(1 for e in a if e["applied"])
        j["stocks"] = len({e["sym"] for e in a if e["applied"]})
        j["possible"] = sum(1 for e in a if e["status"] == "possible" and not e["user"])
        return j

    def _actions_run(self):
        from usfeed import Refused, Yahoo
        j = self.ajob
        y = getattr(self, "yahoo", None) or Yahoo()
        self.yahoo = y
        try:
            syms = j["syms"]
            while j["i"] < len(syms):
                if self.astop.is_set():
                    return
                sym = syms[j["i"]]
                j["current"] = sym
                try:
                    ys = y.splits(quote(sym, safe="&-") + ".NS")
                except Refused as e:
                    j["state"] = "paused"
                    j["note"] = f"{e}; continues on the next evening (meanwhile the prices were checked for split-sized gaps)"
                    for rest in syms[j["i"]:]:          # still catch clear splits from the prices alone
                        if self.astop.is_set():
                            break
                        try:
                            self.refresh_actions(rest)
                        except Exception:
                            log.exception("split check %s", rest)
                    return
                except Exception as e:
                    ys = None                          # unknown to Yahoo or a hiccup: keep what is stored, still scan the prices
                    j["errors"] = (j.get("errors", []) + [f"{sym}: {str(e)[:120]}"])[-30:]
                self.refresh_actions(sym, ys)
                j["i"] += 1
                if j["i"] % 20 == 0:
                    self._save_ajob()
                self.astop.wait(1.5)                   # gentle with Yahoo
            j["state"] = "done"
            j["last_full"] = dt.datetime.now(IST).date().isoformat()
            j["note"] = f"Finished {dt.datetime.now(IST):%Y-%m-%d %H:%M}"
            j["current"] = ""
            j["syms"] = []
        except Exception as e:
            log.exception("actions job")
            j["state"] = "failed"
            j["note"] = str(e)[:300]
        finally:
            self._save_ajob()

    def refresh_actions(self, sym: str, yahoo: list[dict] | None = None):
        rows = self.store.rows("nse", "day", sym)
        self.store.set_actions("nse", sym, resolve(rows, yahoo, self.store.actions("nse", sym)))

    def detect_all(self):
        """After each daily update: look for new split-sized gaps in every stock (no requests)."""
        for sym in self.nse_stocks():
            try:
                self.refresh_actions(sym)
            except Exception:
                log.exception("split check %s", sym)

    # ---------- control ----------
    def attach(self, rest):
        """Called on each Upstox login with the day's REST client: resumes an NSE job that was cut off."""
        self.rest = rest
        if self.job.get("state") == "waiting":
            self._spawn()

    def resume_us(self):
        if self.job.get("state") == "waiting" and self.job.get("market") == "us":
            self._spawn()

    def start(self, market: str, universe: str, intervals: list[str], kind: str = "manual") -> dict:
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
        self.job = {"market": market, "universe": universe, "intervals": ivs, "syms": syms, "i": 0, "state": "running", "kind": kind,
                    "started": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M"), "requests": 0, "rows": 0, "errors": [], "note": "",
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
        if self.job.get("note", "").startswith(("Queued", "Will resume", "Upstox token expired")):
            self.job["note"] = ""
        self.thread = threading.Thread(target=self._run, daemon=True, name="history")
        self.thread.start()

    def status(self) -> dict:
        j = {k: v for k, v in self.job.items() if k != "syms"}
        j["total"] = len(self.job.get("syms") or []) * len(self.job.get("intervals") or [])
        j["stocks"] = len(self.job.get("syms") or [])
        return {"job": j, "coverage": self.store.coverage(), "disk": self.store.disk(), "upstox": bool(self.rest), "eod": self.cfg,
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
            ivs = [i for i in ("day", "15m", "60m") if i in j["intervals"]]     # every stock's daily candles first, then 15m
            steps = [(iv, u) for iv in ivs for u in syms]
            while j["i"] < len(steps):
                if self.stop_flag.is_set():
                    return
                iv, u = steps[j["i"]]
                j["current"] = f"{u['sym']} ({INTERVALS[iv].lower()})"
                try:
                    j["rows"] += self._one(j["market"], iv, u)
                except (PermissionError, Busy):
                    raise
                except Exception as e:
                    log.warning("history %s %s %s: %s", j["market"], u["sym"], iv, e)
                    j["errors"] = (j["errors"] + [f"{u['sym']} {iv}: {str(e)[:160]}"])[-50:]
                j["i"] += 1
                rate = (j["i"] - done0) / max(time.time() - t0, 1)
                j["eta_min"] = round((len(steps) - j["i"]) / rate / 60) if rate > 0 else None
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
            if j.get("market") == "nse" and j["state"] == "done" and "day" in (j.get("intervals") or []):
                try:
                    self.detect_all()
                except Exception:
                    log.exception("split check")
            if j.get("kind") == "eod" and j["state"] in ("done", "stopped", "failed"):
                # one attempt a day: a refusal (Yahoo) or failure is recorded and retried tomorrow, not every minute
                self.cfg["last"][j["market"]] = {"date": j.get("started", "")[:10], "state": j["state"], "rows": j.get("rows", 0),
                                                 "at": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M"), "note": j.get("note", "")[:200]}
                self._save_cfg()
            self.store.save_index()
            self._save_job()

    def _one(self, market: str, iv: str, u: dict) -> int:
        st, sym = self.store, u["sym"]
        before = st.count(market, iv, sym)
        if market == "nse":
            if iv == "60m":
                if not st.last("nse", "15m", sym):
                    st.put("nse", "15m", sym, complete("nse", self._nse_15m(u, None)), name=u.get("name"), key=u.get("key"))
                self._hours(sym)
            else:
                last = st.last(market, iv, sym)
                new = self._nse_day(u, last) if iv == "day" else self._nse_15m(u, last)
                st.put(market, iv, sym, complete(market, new), name=u.get("name"), key=u.get("key"))
                if iv == "15m":
                    self._hours(sym)                 # keep the hourly candles in step, no extra requests
        else:
            new, replace = self._us(u, iv)
            st.put(market, iv, sym, complete(market, new), replace=replace, name=u.get("name"))
        return max(0, st.count(market, iv, sym) - before)

    def _hours(self, sym: str):
        last = self.store.last("nse", "60m", sym)
        base = self.store.rows("nse", "15m", sym, since=last[:10] if last else None)
        self.store.put("nse", "60m", sym, hours_from_15m(base))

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

    def _nse_day(self, u: dict, last: str | None) -> list[list]:
        key = quote(u["key"], safe="")
        today = dt.date.today()
        start = dt.date.fromisoformat(last[:10]) if last else NSE_DAY_FROM
        out, to = [], today
        while to >= start:
            frm = max(start, dt.date(to.year - 10, to.month, min(to.day, 28)) + dt.timedelta(days=1))
            c = self._get(f"/v3/historical-candle/{key}/days/1/{to.isoformat()}/{frm.isoformat()}")
            if not c:
                break
            out += [[ts[:10], float(o), float(h), float(l), float(cl), float(v or 0)] for ts, o, h, l, cl, v, *_ in c]
            to = frm - dt.timedelta(days=1)
        return sorted(out)

    def _nse_15m(self, u: dict, last: str | None) -> list[list]:
        key = quote(u["key"], safe="")
        today = dt.date.today()
        start = dt.date.fromisoformat(last[:10]) if last else NSE_15M_FROM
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
    def _us(self, u: dict, iv: str) -> tuple[list[list], bool]:
        from usfeed import Refused, Yahoo
        if not hasattr(self, "yahoo"):
            self.yahoo = Yahoo()
        last = self.store.last("us", iv, u["sym"])
        rng = {"day": "max", "60m": "730d", "15m": "60d"}[iv]
        if last and iv == "day":
            rng = "1y" if last >= (dt.date.today() - dt.timedelta(days=300)).isoformat() else "max"
        elif last and iv == "60m":
            rng = "60d" if last >= (dt.date.today() - dt.timedelta(days=50)).isoformat() else "730d"
        old = self.store.rows("us", "day", u["sym"], since=(dt.date.today() - dt.timedelta(days=60)).isoformat()) if last and iv == "day" else []
        time.sleep(1.5)                              # gentle: Yahoo throttles quickly
        try:
            r = self.yahoo.chart(u["sym"], rng, {"day": "1d", "60m": "60m", "15m": "15m"}[iv])
        except Refused as e:
            raise Busy(f"{e}; try again later") from e
        if iv == "day" and rng == "max":
            return self._us_from(r, ny=__import__("zoneinfo").ZoneInfo("America/New_York")), bool(last)   # full history: replace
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
