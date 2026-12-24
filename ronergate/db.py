"""SQLite connection and schema bootstrap."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class Database:
    def __init__(self, path: str):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")

    def bootstrap(self, cogs_dir: Path) -> None:
        """Run every schema.sql found under cogs_dir/*/schema.sql."""
        for schema_path in sorted(cogs_dir.glob("*/schema.sql")):
            self._conn.executescript(schema_path.read_text())

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    @contextmanager
    def write_transaction(
        self, busy_timeout_ms: int | None = None
    ) -> Iterator[sqlite3.Connection]:
        """Acquire a RESERVED write lock upfront (BEGIN IMMEDIATE) for shared-WAL safety.

        When busy_timeout_ms is given, it is scoped to this transaction alone and restored
        afterward so other cogs keep SQLite's default wait.
        """
        previous_timeout: int | None = None
        if busy_timeout_ms is not None:
            row = self._conn.execute("PRAGMA busy_timeout").fetchone()
            previous_timeout = int(row[0]) if row is not None else 5000
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        finally:
            if previous_timeout is not None:
                self._conn.execute(f"PRAGMA busy_timeout = {previous_timeout}")

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()
