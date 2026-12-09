"""Persistent log store: one SQLite database on the data volume for every screen's trades, signals and decisions.

Books: "opt" (options scalper), "us" (US stocks), "in" (NSE stocks). The swing scanner's end-of-day setups are kept per date.
Each row keeps its full record as JSON, plus a few indexed columns for lookups. CSV and JSONL are produced only on export,
in the same layout the per-day files used to have, so downloads and the logs zip look as before.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades(book TEXT NOT NULL, date TEXT NOT NULL, n INTEGER NOT NULL, sym TEXT, net REAL,
  data TEXT NOT NULL, PRIMARY KEY(book, date, n));
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY, book TEXT NOT NULL, date TEXT NOT NULL, sym TEXT, decision TEXT,
  data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS signals_day ON signals(book, date);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, book TEXT NOT NULL, date TEXT NOT NULL, t TEXT, sym TEXT,
  kind TEXT, msg TEXT, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS decisions_day ON decisions(book, date);
CREATE TABLE IF NOT EXISTS swing_days(date TEXT PRIMARY KEY, signals TEXT NOT NULL, active TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(book TEXT NOT NULL, date TEXT NOT NULL, name TEXT NOT NULL, body BLOB NOT NULL,
  PRIMARY KEY(book, date, name));
CREATE TABLE IF NOT EXISTS imported(book TEXT NOT NULL, date TEXT NOT NULL, PRIMARY KEY(book, date));
"""

TEXT_KEYS = {"date", "sym", "side", "kind", "type", "key", "expiry", "tin", "tout", "why", "out", "decision", "code", "reason",
             "name", "setup", "settings", "t", "s", "b", "m", "c"}
SWING_COLS = ["date", "sym", "name", "setup", "close", "stop", "tgt", "risk_pct", "atr", "rsi", "volx", "chg_pct", "hist_n",
              "hist_win_pct", "hist_avg_ret", "why"]


def _num(k: str, v):
    """A CSV cell back to a number where it is one (imported files only)."""
    if v is None or v == "":
        return None
    if k in TEXT_KEYS:
        return v
    for f in (int, float):
        try:
            return f(v)
        except ValueError:
            pass
    return {"True": True, "False": False}.get(v, v)


def _round(row: dict) -> dict:
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in row.items()}


def flat_trade(t: dict) -> dict:
    """A trade as one CSV row: market-at-entry fields as f_* columns, settings as compact JSON."""
    s = t.get("settings")
    return {**t, **{f"f_{k}": v for k, v in (t.get("f") or {}).items()},
            "settings": json.dumps(s, separators=(",", ":")) if isinstance(s, dict) else s}


def to_csv(cols: list[str], rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(_round(r))
    return buf.getvalue()


def _dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str, separators=(",", ":"))


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def _x(self, sql: str, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    def _rows(self, sql: str, args=()) -> list[tuple]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # ---------- writes ----------
    def add_trade(self, book: str, date: str, t: dict):
        self._x("INSERT OR REPLACE INTO trades(book,date,n,sym,net,data) VALUES(?,?,?,?,?,?)",
                (book, date, t["n"], t.get("sym"), t.get("net"), _dumps(t)))

    def add_signal(self, book: str, date: str, r: dict):
        self._x("INSERT INTO signals(book,date,sym,decision,data) VALUES(?,?,?,?,?)",
                (book, date, r.get("sym"), r.get("decision"), _dumps(_round(r))))

    def add_decision(self, book: str, date: str, e: dict, data: dict | None = None):
        rec = {"date": date, **e, **({"data": data} if data else {})}
        self._x("INSERT INTO decisions(book,date,t,sym,kind,msg,data) VALUES(?,?,?,?,?,?,?)",
                (book, date, e.get("t"), e.get("s"), e.get("c"), e.get("m"), _dumps(rec)))

    def put_swing(self, date: str, signals: list[dict], active: list[dict]):
        self._x("INSERT OR REPLACE INTO swing_days(date,signals,active) VALUES(?,?,?)", (date, _dumps(signals), _dumps(active)))

    # ---------- reads ----------
    def day_trades(self, book: str, date: str) -> list[dict]:
        return [json.loads(d) for (d,) in self._rows("SELECT data FROM trades WHERE book=? AND date=? ORDER BY n", (book, date))]

    def day_signals(self, book: str, date: str, syms: list[str]) -> list[dict]:
        q = f"SELECT data FROM signals WHERE book=? AND date=? AND sym IN ({','.join('?' * len(syms))}) ORDER BY id"
        return [json.loads(d) for (d,) in self._rows(q, (book, date, *syms))]

    def day_log(self, book: str, date: str, limit: int = 1500) -> list[dict]:
        """The dashboard's decision log for a day, newest first."""
        out = []
        for (d,) in self._rows("SELECT data FROM decisions WHERE book=? AND date=? ORDER BY id DESC LIMIT ?", (book, date, limit)):
            r = json.loads(d)
            out.append({k: r.get(k, "") for k in ("t", "s", "b", "m", "c")})
        return out

    def days(self, book: str) -> list[dict]:
        """Every day with anything saved, newest first, with counts and the day's net P&L."""
        q = """SELECT date, SUM(nt), SUM(net), SUM(ns), SUM(nd) FROM (
                 SELECT date, COUNT(*) nt, SUM(net) net, 0 ns, 0 nd FROM trades WHERE book=:b GROUP BY date
                 UNION ALL SELECT date, 0, 0, COUNT(*), 0 FROM signals WHERE book=:b GROUP BY date
                 UNION ALL SELECT date, 0, 0, 0, COUNT(*) FROM decisions WHERE book=:b GROUP BY date
                 UNION ALL SELECT date, 0, 0, 0, 0 FROM files WHERE book=:b GROUP BY date
                 {swing}) GROUP BY date ORDER BY date DESC"""
        q = q.format(swing="UNION ALL SELECT date, 0, 0, 0, 0 FROM swing_days" if book == "opt" else "")
        return [{"date": d, "trades": nt, "net": round(net or 0, 2), "signals": ns, "decisions": nd}
                for d, nt, net, ns, nd in self._rows(q, {"b": book})]

    def export_day(self, book: str, date: str, trade_cols: list[str], signal_cols: list[str]) -> dict[str, bytes]:
        """A day's logs as the files the app used to write: trades.csv, signals.csv, decisions.jsonl (+ swing files for "opt")."""
        out: dict[str, bytes] = {}
        tr = self.day_trades(book, date)
        if tr:
            out["trades.csv"] = to_csv(trade_cols, [flat_trade(t) for t in tr]).encode()
        sg = [json.loads(d) for (d,) in self._rows("SELECT data FROM signals WHERE book=? AND date=? ORDER BY id", (book, date))]
        if sg:
            out["signals.csv"] = to_csv(signal_cols, sg).encode()
        dc = [d for (d,) in self._rows("SELECT data FROM decisions WHERE book=? AND date=? ORDER BY id", (book, date))]
        if dc:
            out["decisions.jsonl"] = ("\n".join(dc) + "\n").encode()
        if book == "opt":
            sw = self._rows("SELECT signals, active FROM swing_days WHERE date=?", (date,))
            if sw:
                sigs = json.loads(sw[0][0])
                out["swing_signals.csv"] = to_csv(SWING_COLS, [{**s, "hist_n": (s.get("hist") or {}).get("n"),
                                                                "hist_win_pct": (s.get("hist") or {}).get("win_pct"),
                                                                "hist_avg_ret": (s.get("hist") or {}).get("avg_ret")} for s in sigs]).encode()
                out["swing_active.json"] = json.dumps(json.loads(sw[0][1]), indent=1).encode()
        for name, body in self._rows("SELECT name, body FROM files WHERE book=? AND date=? ORDER BY name", (book, date)):
            out.setdefault(name, body)
        return out

    def backup_bytes(self) -> bytes:
        """A consistent copy of the whole database, safe to take while the app writes."""
        tmp = self.path.with_suffix(".backup")
        with self.lock:
            dst = sqlite3.connect(str(tmp))
            self.db.backup(dst)
            dst.close()
        b = tmp.read_bytes()
        tmp.unlink(missing_ok=True)
        return b

    def stats(self) -> dict:
        n = {t: self._rows(f"SELECT COUNT(*) FROM {t}")[0][0] for t in ("trades", "swing_days")}
        n.update({t: self._rows(f"SELECT COALESCE(MAX(id), 0) FROM {t}")[0][0] for t in ("signals", "decisions")})  # cheap: no full scan
        return {"path": str(self.path), "bytes": sum(f.stat().st_size for f in (self.path, Path(str(self.path) + "-wal")) if f.exists()), **n}

    # ---------- one-time import of the old per-day files ----------
    def import_dir(self, book: str, root: Path) -> int:
        """Load each <root>/YYYY-MM-DD folder of CSV/JSONL logs once. The files stay where they are. Returns days imported."""
        if not root.exists():
            return 0
        done = {d for (d,) in self._rows("SELECT date FROM imported WHERE book=?", (book,))}
        n = 0
        for d in sorted(root.glob("????-??-??")):
            if not d.is_dir() or d.name in done:
                continue
            date = d.name
            with self.lock:
                self.db.execute("BEGIN")
                try:
                    self._import_day(book, date, d)
                    self.db.execute("INSERT INTO imported(book,date) VALUES(?,?)", (book, date))
                    self.db.execute("COMMIT")
                    n += 1
                except Exception:
                    self.db.execute("ROLLBACK")
                    raise
        return n

    def _import_day(self, book: str, date: str, d: Path):
        db = self.db
        for f in sorted(d.iterdir()):
            if not f.is_file():
                continue
            if f.name == "trades.csv":
                for i, r in enumerate(csv.DictReader(io.StringIO(f.read_text(encoding="utf-8"))), 1):
                    t = {k: _num(k, v) for k, v in r.items() if k}
                    t["n"] = t.get("n") or i
                    db.execute("INSERT OR REPLACE INTO trades(book,date,n,sym,net,data) VALUES(?,?,?,?,?,?)",
                               (book, date, t["n"], t.get("sym"), t.get("net"), _dumps(t)))
            elif f.name == "signals.csv":
                for r in csv.DictReader(io.StringIO(f.read_text(encoding="utf-8"))):
                    s = {k: _num(k, v) for k, v in r.items() if k}
                    db.execute("INSERT INTO signals(book,date,sym,decision,data) VALUES(?,?,?,?,?)",
                               (book, date, s.get("sym"), s.get("decision"), _dumps(s)))
            elif f.name == "decisions.jsonl":
                for line in f.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    db.execute("INSERT INTO decisions(book,date,t,sym,kind,msg,data) VALUES(?,?,?,?,?,?,?)",
                               (book, date, e.get("t"), e.get("s"), e.get("c"), e.get("m"), _dumps(e)))
            elif f.name == "swing_signals.csv" and book == "opt":
                sigs = []
                for r in csv.DictReader(io.StringIO(f.read_text(encoding="utf-8"))):
                    s = {k: _num(k, v) for k, v in r.items() if k}
                    s["hist"] = {"n": s.pop("hist_n", None), "win_pct": s.pop("hist_win_pct", None), "avg_ret": s.pop("hist_avg_ret", None)}
                    sigs.append(s)
                act = d / "swing_active.json"
                db.execute("INSERT OR REPLACE INTO swing_days(date,signals,active) VALUES(?,?,?)",
                           (date, _dumps(sigs), act.read_text(encoding="utf-8") if act.exists() else "[]"))
            elif f.name == "swing_active.json" and (d / "swing_signals.csv").exists():
                continue
            else:                                        # anything else (older-layout trades_old_*.csv): kept byte for byte
                db.execute("INSERT OR REPLACE INTO files(book,date,name,body) VALUES(?,?,?,?)", (book, date, f.name, f.read_bytes()))


_STORES: dict[str, Store] = {}
_SL = threading.Lock()


def get(path: Path) -> Store:
    """One shared Store per database file."""
    key = str(Path(path).resolve())
    with _SL:
        if key not in _STORES:
            _STORES[key] = Store(Path(path))
        return _STORES[key]
