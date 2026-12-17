# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""SQLite connection management, transactions, migrations, and writer locking."""

from __future__ import annotations

import fcntl
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import migrations
from .models import ErrorCode, ServiceError

#: Busy timeout enforced on every connection.
DEFAULT_BUSY_TIMEOUT_MS = 5000
#: Default SQLite read/concurrency tuning. These are safe for WAL mode and are
#: overridden by ``[storage]`` configuration when the service is constructed.
DEFAULT_WAL_AUTOCHECKPOINT_PAGES = 10000
DEFAULT_CACHE_SIZE_KIB = 16384
DEFAULT_MMAP_SIZE_BYTES = 268435456
DEFAULT_JOURNAL_SIZE_LIMIT_BYTES = 67108864
#: Bounded poll interval for lock acquisition. Zero uses SQLite's busy handler.
DEFAULT_BUSY_POLL_MAX_MS = 10


class DatabaseError(RuntimeError):
    """Base class for database infrastructure failures."""


class DatabaseLockedError(DatabaseError):
    """Another process already owns the database writer lock."""


class MigrationError(DatabaseError):
    """A migration could not be applied."""


class SchemaTooNewError(MigrationError):
    """The database schema is newer than this build understands."""


def utcnow() -> datetime:
    """Return the current timezone-aware UTC time."""
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    """Serialize a datetime as ISO-8601 UTC with a ``Z`` suffix."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_iso(text: str) -> datetime:
    """Parse an ISO-8601 timestamp, accepting a trailing ``Z``."""
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


_STORAGE_FULL_MARKERS = (
    "readonly",
    "read-only",
    "disk is full",
    "database or disk is full",
    "no space left",
)
_STORAGE_UNAVAILABLE_MARKERS = (
    "disk i/o error",
    "unable to open database",
    "database is locked",
    "database table is locked",
)


def _storage_service_error(exc: sqlite3.OperationalError) -> ServiceError | None:
    """Translate storage-level SQLite failures into structured service errors."""
    text = str(exc).lower()
    if any(marker in text for marker in _STORAGE_FULL_MARKERS):
        return ServiceError(ErrorCode.STORAGE_FULL, "storage is read-only or full")
    if any(marker in text for marker in _STORAGE_UNAVAILABLE_MARKERS):
        return ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "storage backend is unavailable")
    return None


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _split_statements(script: str) -> list[str]:
    """Split a SQL script into complete statements without an implicit commit."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    if buffer.strip():
        raise MigrationError(f"incomplete SQL statement in migration: {buffer.strip()[:80]!r}")
    return statements


class lock_file:
    """Exclusive, non-blocking process lock for the database writer.

    The lock is advisory and intended to prevent two independent gateway
    writers from opening the same database. Locks are released automatically
    when the file descriptor closes, including on process crash.
    """

    def __init__(self, path: str | Path, *, blocking: bool = False) -> None:
        self.path = Path(path)
        self.blocking = blocking
        self._fd: int | None = None

    def __enter__(self) -> lock_file:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        flags = fcntl.LOCK_EX if self.blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError as exc:
            os.close(fd)
            raise DatabaseLockedError(
                f"database writer lock is already held by another process: {self.path}"
            ) from exc
        self._fd = fd
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class Database:
    """Thread-safe SQLite access for one writer process."""

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_ms: int | None = None,
        check_same_thread: bool = False,
        wal_autocheckpoint_pages: int = DEFAULT_WAL_AUTOCHECKPOINT_PAGES,
        cache_size_kib: int = DEFAULT_CACHE_SIZE_KIB,
        mmap_size_bytes: int = DEFAULT_MMAP_SIZE_BYTES,
        journal_size_limit_bytes: int = DEFAULT_JOURNAL_SIZE_LIMIT_BYTES,
        busy_poll_max_ms: int = DEFAULT_BUSY_POLL_MAX_MS,
    ) -> None:
        self.path = Path(path)
        self._busy_timeout_explicit = busy_timeout_ms is not None
        self.busy_timeout_ms = DEFAULT_BUSY_TIMEOUT_MS if busy_timeout_ms is None else int(busy_timeout_ms)
        self.check_same_thread = check_same_thread
        self.wal_autocheckpoint_pages = max(0, int(wal_autocheckpoint_pages))
        self.cache_size_kib = max(1, int(cache_size_kib))
        self.mmap_size_bytes = max(0, int(mmap_size_bytes))
        self.journal_size_limit_bytes = max(0, int(journal_size_limit_bytes))
        self.busy_poll_max_ms = max(0, int(busy_poll_max_ms))
        self._memory = str(path) == ":memory:"
        self._local = threading.local()
        self._shared: sqlite3.Connection | None = None
        self._shared_guard = threading.Lock()
        if not self._memory:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def busy_timeout_explicit(self) -> bool:
        """Whether ``busy_timeout_ms`` was supplied explicitly at construction."""
        return self._busy_timeout_explicit

    def configure_sqlite(
        self,
        *,
        busy_timeout_ms: int | None = None,
        wal_autocheckpoint_pages: int | None = None,
        cache_size_kib: int | None = None,
        mmap_size_bytes: int | None = None,
        journal_size_limit_bytes: int | None = None,
        busy_poll_max_ms: int | None = None,
    ) -> None:
        """Apply concurrency/cache settings and update an already-open connection."""
        if busy_timeout_ms is not None:
            self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        if wal_autocheckpoint_pages is not None:
            self.wal_autocheckpoint_pages = max(0, int(wal_autocheckpoint_pages))
        if cache_size_kib is not None:
            self.cache_size_kib = max(1, int(cache_size_kib))
        if mmap_size_bytes is not None:
            self.mmap_size_bytes = max(0, int(mmap_size_bytes))
        if journal_size_limit_bytes is not None:
            self.journal_size_limit_bytes = max(0, int(journal_size_limit_bytes))
        if busy_poll_max_ms is not None:
            self.busy_poll_max_ms = max(0, int(busy_poll_max_ms))
        connection = getattr(self._local, "connection", None)
        if connection is None and self._memory:
            connection = self._shared
        if connection is not None:
            self._apply_pragmas(connection)

    def _apply_pragmas(self, connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
        connection.execute("PRAGMA synchronous=NORMAL")
        if self._memory:
            return
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute(f"PRAGMA cache_size=-{int(self.cache_size_kib)}")
        if self.mmap_size_bytes > 0:
            with suppress(sqlite3.OperationalError):
                connection.execute(f"PRAGMA mmap_size={int(self.mmap_size_bytes)}")
        if self.journal_size_limit_bytes > 0:
            with suppress(sqlite3.OperationalError):
                connection.execute(f"PRAGMA journal_size_limit={int(self.journal_size_limit_bytes)}")
        # Keep WAL checkpointing bounded. A very small page threshold makes
        # bulk writes checkpoint constantly and stalls the single writer; a
        # larger bound trades a somewhat larger WAL for steadier commits.
        connection.execute(f"PRAGMA wal_autocheckpoint={int(self.wal_autocheckpoint_pages)}")

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(self.path),
            timeout=self.busy_timeout_ms / 1000.0,
            check_same_thread=self.check_same_thread,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        if not self._memory:
            connection.execute("PRAGMA journal_mode=WAL")
        self._apply_pragmas(connection)
        return connection

    def connect(self) -> sqlite3.Connection:
        """Return this thread's configured connection, opening it on demand."""
        if self._memory:
            with self._shared_guard:
                if self._shared is None:
                    self._shared = self._open()
                return self._shared
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = self._open()
            self._local.connection = connection
        return connection

    def close(self) -> None:
        """Close the current thread's connection (and a shared memory DB)."""
        if self._memory:
            with self._shared_guard:
                if self._shared is not None:
                    self._shared.close()
                    self._shared = None
            return
        connection = getattr(self._local, "connection", None)
        if connection is not None:
            connection.close()
            self._local.connection = None

    @contextmanager
    def transaction(self, *, busy_timeout_ms: int | None = None) -> Iterator[sqlite3.Connection]:
        """Run a block inside ``BEGIN IMMEDIATE`` and commit or roll back.

        Nested calls join the outer transaction; the outermost call owns the
        commit. This keeps service helpers composable without savepoint drift.
        ``busy_timeout_ms`` optionally applies a shorter wait for best-effort
        writes such as telemetry flushes.

        Lock acquisition polls with a short bounded sleep instead of SQLite's
        escalating busy-handler backoff, which can sleep 50-100 ms between
        retries and starve a reader's watermark or telemetry write behind a
        steady writer.
        """
        connection = self.connect()
        if connection.in_transaction:
            yield connection
            return
        previous_timeout = self.busy_timeout_ms
        budget_ms = previous_timeout if busy_timeout_ms is None else max(1, int(busy_timeout_ms))
        poll_max_ms = self.busy_poll_max_ms
        if poll_max_ms > 0:
            # Disable SQLite's internal escalating backoff for BEGIN IMMEDIATE
            # and poll at a bounded short interval so waiters make regular
            # progress without becoming a GIL-heavy tight loop.
            restore_timeout: int | None = previous_timeout
            connection.execute("PRAGMA busy_timeout=0")
        else:
            restore_timeout = None
            if busy_timeout_ms is not None:
                restore_timeout = previous_timeout
                connection.execute(f"PRAGMA busy_timeout={budget_ms}")
        try:
            if poll_max_ms > 0:
                deadline = time.monotonic() + budget_ms / 1000.0
                poll_cap = poll_max_ms / 1000.0
                delay = min(0.0005, poll_cap)
                while True:
                    try:
                        connection.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as exc:
                        if not _is_busy_error(exc):
                            mapped = _storage_service_error(exc)
                            if mapped is not None:
                                raise mapped from exc
                            raise
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            mapped = _storage_service_error(exc)
                            if mapped is not None:
                                raise mapped from exc
                            raise
                        time.sleep(min(delay, remaining))
                        delay = min(delay * 1.5, poll_cap)
            else:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    mapped = _storage_service_error(exc)
                    if mapped is not None:
                        raise mapped from exc
                    raise
            try:
                yield connection
            except BaseException as exc:
                connection.rollback()
                if isinstance(exc, sqlite3.OperationalError):
                    mapped = _storage_service_error(exc)
                    if mapped is not None:
                        raise mapped from exc
                raise
            try:
                connection.commit()
            except sqlite3.OperationalError as exc:
                connection.rollback()
                mapped = _storage_service_error(exc)
                if mapped is not None:
                    raise mapped from exc
                raise
        finally:
            if restore_timeout is not None:
                with suppress(sqlite3.Error):
                    connection.execute(f"PRAGMA busy_timeout={int(restore_timeout)}")

    def try_autocommit_write(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
        *,
        busy_timeout_ms: int = 50,
    ) -> bool:
        """Run one best-effort UPDATE/INSERT without starting a transaction.

        Used for throttled session metadata touches: a busy writer must not
        block a read request, so lock contention skips the touch and returns
        ``False``. If the connection is already inside a transaction the
        statement joins that transaction and errors propagate normally.
        """
        connection = self.connect()
        if connection.in_transaction:
            connection.execute(sql, params)
            return True
        previous = self.busy_timeout_ms
        try:
            if busy_timeout_ms != previous:
                connection.execute(f"PRAGMA busy_timeout={max(1, int(busy_timeout_ms))}")
            connection.execute(sql, params)
            return True
        except sqlite3.Error:
            return False
        finally:
            if busy_timeout_ms != previous:
                with suppress(sqlite3.Error):
                    connection.execute(f"PRAGMA busy_timeout={previous}")

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """Hold one short read snapshot for a single read call.

        A feed watermark must be derived from the same snapshot as the results
        it accompanies. Do not cache or reuse this snapshot across calls.
        """
        connection = self.connect()
        if connection.in_transaction:
            yield connection
            return
        try:
            connection.execute("BEGIN")
        except sqlite3.OperationalError as exc:
            mapped = _storage_service_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        try:
            yield connection
        except BaseException:
            connection.rollback()
            raise
        try:
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            mapped = _storage_service_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    def schema_version(self) -> int:
        connection = self.connect()
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if row is None:
            return 0
        version_row = connection.execute(
            "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
        ).fetchone()
        assert version_row is not None
        return int(version_row["version"])

    def migrate(self) -> int:
        """Apply all pending migrations in order and return the new version."""
        connection = self.connect()
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        versions = [version for version, _, _ in migrations.MIGRATIONS]
        if versions != sorted(set(versions)):
            raise MigrationError("migration versions must be unique and ascending")
        current = self.schema_version()
        if current > migrations.MAX_VERSION:
            raise SchemaTooNewError(
                f"database schema version {current} is newer than supported version {migrations.MAX_VERSION}"
            )
        for version, description, script in migrations.MIGRATIONS:
            if version <= current:
                continue
            statements = _split_statements(script)
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in statements:
                    connection.execute(statement)
                if version == 4:
                    # The Phase B backfill needs Python-normalized semantic
                    # fingerprints and ancestry checks. It runs inside the
                    # migration transaction so a failure leaves schema v3 intact.
                    from .knowledge import backfill_persistence_v2

                    backfill_persistence_v2(connection)
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, iso(utcnow())),
                )
                connection.commit()
            except BaseException as exc:
                connection.rollback()
                from .evidence import redact_text

                safe_message = redact_text(str(exc))
                raise MigrationError(f"migration {version} ({description}) failed: {safe_message}") from exc
            current = version
        if current >= 4:
            objects: dict[str, set[str]] = {"table": set(), "view": set(), "index": set()}
            for row in connection.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view', 'index')"
            ).fetchall():
                objects[str(row["type"])].add(str(row["name"]))
            missing: list[str] = []
            missing.extend(
                statement for name, statement in migrations.V4_TABLES if name not in objects["table"]
            )
            for table, column, statement in migrations.V4_COLUMNS:
                columns = {
                    str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if column not in columns:
                    missing.append(statement)
            missing.extend(
                statement for name, statement in migrations.V4_VIEWS if name not in objects["view"]
            )
            missing.extend(
                statement for name, statement in migrations.V4_INDEXES if name not in objects["index"]
            )
            # Backfill the derived identifier index when schema-4 healing just
            # created the table, or when a pre-backfill schema-4 database has
            # revisions but an empty identifier table. Both repairs are
            # idempotent; ``index_rebuild`` remains the canonical repair tool.
            repair_identifiers = "entry_identifiers" not in objects["table"]
            if not repair_identifiers:
                has_identifier = (
                    connection.execute("SELECT 1 FROM entry_identifiers LIMIT 1").fetchone() is not None
                )
                if not has_identifier:
                    has_revision = (
                        connection.execute("SELECT 1 FROM entry_revisions LIMIT 1").fetchone() is not None
                    )
                    repair_identifiers = has_revision
            if missing or repair_identifiers:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    for statement in missing:
                        connection.execute(statement)
                    if repair_identifiers:
                        from .knowledge import backfill_entry_identifiers

                        backfill_entry_identifiers(connection)
                    connection.commit()
                except BaseException as exc:
                    connection.rollback()
                    from .evidence import redact_text

                    raise MigrationError(
                        f"schema v4 object migration failed: {redact_text(str(exc))}"
                    ) from exc
        return current

    def verify_migrations(self) -> dict[str, Any]:
        """Report applied, pending, and integrity state for operator diagnostics."""
        connection = self.connect()
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        applied: list[int] = []
        if row is not None:
            applied = [
                int(item["version"])
                for item in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
        expected = [version for version, _, _ in migrations.MIGRATIONS]
        pending = [version for version in expected if version not in applied]
        integrity = self.integrity_check()
        return {
            "schema_version": self.schema_version(),
            "target_version": migrations.MAX_VERSION,
            "applied": applied,
            "pending": pending,
            "integrity": integrity,
            "ok": not pending and integrity == "ok",
        }

    def backup_to(self, path: str | Path) -> Path:
        """Create an online backup using SQLite's backup API."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = sqlite3.connect(str(target))
        try:
            self.connect().backup(destination)
            destination.commit()
        finally:
            destination.close()
        return target

    def integrity_check(self) -> str:
        """Return ``ok`` for a healthy database, otherwise the reported problems."""
        rows = self.connect().execute("PRAGMA integrity_check").fetchall()
        if not rows:
            return "no result"
        messages = [str(row[0]) for row in rows]
        if messages == ["ok"]:
            return "ok"
        return "\n".join(messages)

    def database_epoch(self) -> str:
        """Return the current opaque database epoch."""
        return database_epoch(self.connect())

    def rotate_epoch(self) -> str:
        """Rotate the database epoch, invalidating every outstanding cursor."""
        with self.transaction() as connection:
            return rotate_database_epoch(connection)


def get_metadata(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """Read one metadata value, returning ``default`` when the key is absent."""
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def set_metadata(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Insert or replace one metadata value inside the caller's transaction."""
    conn.execute(
        "INSERT INTO metadata (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def database_epoch(conn: sqlite3.Connection) -> str:
    """Return the opaque database epoch, creating it if an older schema lacks it."""
    row = conn.execute("SELECT value FROM metadata WHERE key = 'database_epoch'").fetchone()
    if row is not None:
        return str(row["value"])
    value = secrets.token_hex(16)
    conn.execute(
        "INSERT INTO metadata (key, value) VALUES ('database_epoch', ?) ON CONFLICT(key) DO NOTHING",
        (value,),
    )
    row = conn.execute("SELECT value FROM metadata WHERE key = 'database_epoch'").fetchone()
    return str(row["value"]) if row is not None else value


def rotate_database_epoch(conn: sqlite3.Connection) -> str:
    """Rotate the opaque database epoch inside the caller's transaction."""
    value = secrets.token_hex(16)
    conn.execute(
        "INSERT INTO metadata (key, value) VALUES ('database_epoch', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (value,),
    )
    return value


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "Database",
    "DatabaseError",
    "DatabaseLockedError",
    "MigrationError",
    "SchemaTooNewError",
    "database_epoch",
    "get_metadata",
    "iso",
    "lock_file",
    "parse_iso",
    "rotate_database_epoch",
    "set_metadata",
    "utcnow",
]
