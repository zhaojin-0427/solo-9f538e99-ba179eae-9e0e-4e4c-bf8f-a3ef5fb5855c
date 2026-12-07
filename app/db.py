"""SQLite persistence.

Every state-changing service call runs in a single ``BEGIN IMMEDIATE``
transaction, so two concurrent requests (a scan and a cut order, or two cut
orders) are serialised and never observe a torn intermediate state.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_DATABASE_PATH = os.environ.get(
    "CUTROLL_DATABASE_PATH",
    str(Path(__file__).resolve().parent.parent / "data" / "cutroll.db"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rolls (
    id TEXT PRIMARY KEY,
    frame_count INTEGER NOT NULL,
    allowed_gaps TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gap_state (
    roll_id TEXT NOT NULL REFERENCES rolls(id),
    gap INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('cut', 'pending_report')),
    cut_order_id TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (roll_id, gap)
);
CREATE INDEX IF NOT EXISTS idx_gap_state_order ON gap_state(cut_order_id);

CREATE TABLE IF NOT EXISTS cut_orders (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id),
    gaps TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending_report', 'reported_cut', 'reported_untouched')),
    created_at TEXT NOT NULL,
    reported_at TEXT,
    report_outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_cut_orders_roll ON cut_orders(roll_id);

CREATE TABLE IF NOT EXISTS scans (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id),
    start_frame INTEGER NOT NULL,
    end_frame INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'completed')),
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_scans_roll ON scans(roll_id);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref TEXT,
    payload TEXT,
    accepted INTEGER NOT NULL,
    reason_code TEXT,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_ref ON attempts(ref);

-- 装套凭条：每次装套 / 换槽发一张新凭条；旧凭条永久保留供查片。
CREATE TABLE IF NOT EXISTS sleeve_vouchers (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id),
    start_frame INTEGER NOT NULL,
    end_frame INTEGER NOT NULL,
    slot TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('load', 'move')),
    status TEXT NOT NULL CHECK (status IN ('current', 'superseded', 'void')),
    supersedes TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sleeve_vouchers_roll ON sleeve_vouchers(roll_id);

-- 槽位占用：一条片条最多占一槽，一槽同时只放一条（部分唯一索引兜底）。
CREATE TABLE IF NOT EXISTS placements (
    roll_id TEXT NOT NULL REFERENCES rolls(id),
    start_frame INTEGER NOT NULL,
    end_frame INTEGER NOT NULL,
    slot TEXT NOT NULL,
    voucher_id TEXT NOT NULL REFERENCES sleeve_vouchers(id),
    status TEXT NOT NULL CHECK (status IN ('active', 'ended')),
    created_at TEXT NOT NULL,
    ended_at TEXT,
    PRIMARY KEY (roll_id, start_frame, end_frame)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_placements_active_slot
    ON placements(slot) WHERE status = 'active';
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    def __init__(self, path: str | None = None) -> None:
        self.path = os.path.abspath(path or DEFAULT_DATABASE_PATH)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialise writers with an immediate transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Reads run inside one deferred transaction: every statement in the
        block observes the same committed snapshot (WAL read snapshot), so a
        voucher lookup and the strip locations it reports can never be torn
        by a writer committing in between."""
        conn = self._connect()
        try:
            conn.execute("BEGIN DEFERRED")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def dump_gaps(gaps: list[int]) -> str:
    return json.dumps(sorted(gaps), separators=(",", ":"))


def load_gaps(raw: str) -> list[int]:
    value = json.loads(raw)
    return [int(gap) for gap in value]
