"""History: one row of numbers per sample, plus a log of things that happened."""

from __future__ import annotations

import sqlite3
import threading
import time

METRICS = [
    "cpu", "temp", "mem_pct", "load1", "disk_pct",
    "wifi_dbm", "wifi_mbit", "rx_bps", "tx_bps",
    "nas_ms", "nas_up", "nas_mounted", "nas_used",
    "nc_up", "nc_ms", "nc_mem",
]

RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")  # easy on the SSD
            cols = ", ".join(f"{m} REAL" for m in METRICS)
            self.db.execute(f"CREATE TABLE IF NOT EXISTS samples (ts INTEGER PRIMARY KEY, {cols})")
            have = {r[1] for r in self.db.execute("PRAGMA table_info(samples)")}
            for m in METRICS:  # columns added in later versions
                if m not in have:
                    self.db.execute(f"ALTER TABLE samples ADD COLUMN {m} REAL")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ts INTEGER, kind TEXT, level TEXT, message TEXT)")
            self.db.execute("CREATE INDEX IF NOT EXISTS events_ts ON events(ts)")
            self.db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")

    # ---- samples
    def add_sample(self, ts: int, values: dict) -> None:
        cols = ["ts"] + METRICS
        row = [ts] + [values.get(m) for m in METRICS]
        q = f"INSERT OR REPLACE INTO samples ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        with self.lock:
            self.db.execute(q, row)

    def history(self, range_name: str, points: int = 240, now: int | None = None) -> dict:
        span = RANGES.get(range_name)
        if span is None:
            raise ValueError("unknown range")
        now = now or int(time.time())
        start = now - span
        bucket = max(1, span // points)
        avgs = ", ".join(f"AVG({m})" for m in METRICS)
        # nas_up / nc_up: keep the worst value in each bucket so short outages still show.
        q = (f"SELECT (ts / {bucket}) * {bucket} AS b, {avgs}, MIN(nas_up), MIN(nc_up)"
             f" FROM samples WHERE ts >= ? GROUP BY b ORDER BY b")
        with self.lock:
            rows = self.db.execute(q, (start,)).fetchall()
        series: dict = {"t": [r[0] for r in rows]}
        for i, m in enumerate(METRICS, start=1):
            series[m] = [None if r[i] is None else round(r[i], 2) for r in rows]
        n = len(METRICS)
        series["nas_up"] = [r[n + 1] for r in rows]
        series["nc_up"] = [r[n + 2] for r in rows]
        return {"range": range_name, "start": start, "end": now, "bucket": bucket, "series": series}

    # ---- events
    def add_event(self, kind: str, level: str, message: str, ts: int | None = None) -> None:
        with self.lock:
            self.db.execute("INSERT INTO events (ts, kind, level, message) VALUES (?,?,?,?)",
                            (ts or int(time.time()), kind, level, message))

    def events(self, limit: int = 100, since: int = 0) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT ts, kind, level, message FROM events WHERE ts >= ?"
                " ORDER BY id DESC LIMIT ?", (since, limit)).fetchall()
        return [{"ts": r[0], "kind": r[1], "level": r[2], "message": r[3]} for r in rows]

    def count_events(self, kind: str, since: int) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM events WHERE kind=? AND ts>=?",
                                   (kind, since)).fetchone()[0]

    # ---- small key/value memory (last boot id etc.)
    def get(self, k: str) -> str | None:
        with self.lock:
            r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def put(self, k: str, v: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, v))

    def prune(self, keep_days: int, now: int | None = None) -> None:
        cutoff = (now or int(time.time())) - keep_days * 86400
        with self.lock:
            self.db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            # events are small; keep them 3x as long
            self.db.execute("DELETE FROM events WHERE ts < ?", (cutoff - 2 * keep_days * 86400,))
