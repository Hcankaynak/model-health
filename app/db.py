"""SQLite storage: sweeps, their measurements, settings from the admin page, and visits."""

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sweeps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL,
    completed_at REAL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS sweeps_started ON sweeps(started_at);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY,
    sweep_id INTEGER NOT NULL REFERENCES sweeps(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    at REAL NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    ttft_s REAL,
    total_s REAL,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    cached_input_tokens INTEGER,
    tps REAL,
    streamed INTEGER,
    truncated INTEGER,
    finish_reason TEXT,
    text_chars INTEGER
);
CREATE INDEX IF NOT EXISTS samples_sweep ON samples(sweep_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS visits (
    day TEXT NOT NULL,      -- local date, YYYY-MM-DD
    visitor TEXT NOT NULL,  -- random id from the visitor's cookie
    views INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (day, visitor)
) WITHOUT ROWID;
"""
COLUMNS = (
    "at", "status", "http_status", "ttft_s", "total_s", "output_tokens",
    "reasoning_tokens", "cached_input_tokens", "tps", "streamed", "truncated",
    "finish_reason", "text_chars",
)  # fmt: skip


class Database:
    """All calls are short and run on the event loop's thread."""

    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # The file can hold the gateway key, so only this user may read it.
            Path(path).touch(mode=0o600)
            Path(path).chmod(0o600)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def get_setting(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value) -> None:
        """Save a JSON value; None removes the setting."""
        with self.conn:
            if value is None:
                self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                self.conn.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                    (key, json.dumps(value)),
                )

    def start_sweep(self, started_at: float) -> int:
        with self.conn:
            cur = self.conn.execute("INSERT INTO sweeps(started_at) VALUES (?)", (started_at,))
        return cur.lastrowid

    def finish_sweep(self, sweep_id: int, completed_at: float, error: str | None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE sweeps SET completed_at = ?, error = ? WHERE id = ?",
                (completed_at, error, sweep_id),
            )

    def add_sample(self, sweep_id: int, model: str, sample: dict) -> None:
        marks = ", ".join("?" * (len(COLUMNS) + 2))
        with self.conn:
            self.conn.execute(
                f"INSERT INTO samples(sweep_id, model, {', '.join(COLUMNS)}) VALUES ({marks})",
                (sweep_id, model, *(sample[c] for c in COLUMNS)),
            )

    def prune(self, before: float) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM sweeps WHERE started_at < ?", (before,))

    def history(self, since: float) -> dict:
        """Tokens/sec per model, aligned to the list of completed sweeps.

        Sweeps where everything failed are still listed, so an outage shows as a gap.
        """
        sweeps = self.conn.execute(
            "SELECT id, started_at FROM sweeps "
            "WHERE started_at >= ? AND completed_at IS NOT NULL ORDER BY id",
            (since,),
        ).fetchall()
        position = {row["id"]: i for i, row in enumerate(sweeps)}
        series: dict[str, list] = {}
        rows = self.conn.execute(
            "SELECT sweep_id, model, AVG(tps) AS tps FROM samples "
            "WHERE sweep_id IN (SELECT id FROM sweeps WHERE started_at >= ?) "
            "GROUP BY sweep_id, model ORDER BY model",
            (since,),
        )
        for row in rows:
            if row["sweep_id"] in position:
                values = series.setdefault(row["model"], [None] * len(sweeps))
                values[position[row["sweep_id"]]] = row["tps"]
        return {"sweeps": [row["started_at"] for row in sweeps], "series": series}

    def add_visit(self, day: str, visitor: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO visits(day, visitor) VALUES (?, ?) "
                "ON CONFLICT(day, visitor) DO UPDATE SET views = views + 1",
                (day, visitor),
            )

    def visit_totals(self, since_day: str) -> dict:
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT visitor) AS visitors, COALESCE(SUM(views), 0) AS views "
            "FROM visits WHERE day >= ?",
            (since_day,),
        ).fetchone()
        return {"visitors": row["visitors"], "views": row["views"]}

    def prune_visits(self, before_day: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM visits WHERE day < ?", (before_day,))
