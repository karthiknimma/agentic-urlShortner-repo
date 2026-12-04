"""SQLite-backed link store."""
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
    code       TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    hits       INTEGER NOT NULL DEFAULT 0
);
"""


class LinkStore:
    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.conn.executescript(SCHEMA)

    def add(self, code, url, expires_at=None):
        with self.lock:
            self.conn.execute(
                "INSERT INTO links (code, url, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (code, url, datetime.now(timezone.utc).isoformat(),
                 expires_at.isoformat() if expires_at else None),
            )
            self.conn.commit()

    def get(self, code):
        with self.lock:
            row = self.conn.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
        return dict(row) if row else None

    def get_active(self, code, now):
        row = self.get(code)
        if row and row["expires_at"] and datetime.fromisoformat(row["expires_at"]) <= now:
            return None
        return row

    def hit(self, code):
        with self.lock:
            self.conn.execute("UPDATE links SET hits = hits + 1 WHERE code = ?", (code,))
            self.conn.commit()
