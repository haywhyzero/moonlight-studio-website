"""SQLite/libSQL persistence for orders, codes, entitlements, and usage.

Local development and tests use Python's built-in ``sqlite3``. Production can
point at a remote libSQL database (Turso) by setting ``TURSO_DATABASE_URL`` and
``TURSO_AUTH_TOKEN``; the rest of the service never needs to know which backend
is active.

The remote driver returns plain tuples, has no ``row_factory``, and reports
constraint failures as ``ValueError``.  The small adapters below restore the
``sqlite3`` surface the service already relies on: string-indexed rows,
``rowcount``/``lastrowid``, explicit transactions, and ``sqlite3.IntegrityError``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import libsql as _libsql
except ImportError:  # pragma: no cover - only required for remote mode
    _libsql = None

LOGGER = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    reference TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    email TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    term TEXT NOT NULL,
    amount_kobo INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    claim_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    paid_at TEXT,
    receipt_sent_at TEXT
);

CREATE TABLE IF NOT EXISTS subscription_codes (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE REFERENCES orders(id),
    code_hash TEXT NOT NULL UNIQUE,
    plan_id TEXT NOT NULL,
    term TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unused',
    created_at TEXT NOT NULL,
    redeemed_at TEXT,
    redeemed_device TEXT
);

-- One subscription code can be active on several devices. Each row is a
-- device-bound entitlement with its own signed token, but every device shares
-- the code's start/expiry window and daily usage pool.
CREATE TABLE IF NOT EXISTS entitlements (
    id TEXT PRIMARY KEY,
    code_id TEXT NOT NULL REFERENCES subscription_codes(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    plan_id TEXT NOT NULL,
    term TEXT NOT NULL,
    device_id TEXT NOT NULL,
    device_name TEXT,
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    last_usage_at TEXT,
    UNIQUE (code_id, device_id)
);

-- Usage is counted per subscription code, not per device, so three devices
-- cannot multiply the daily allowance.
CREATE TABLE IF NOT EXISTS usage_daily (
    code_id TEXT NOT NULL REFERENCES subscription_codes(id),
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code_id, day)
);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id TEXT NOT NULL,
    entitlement_id TEXT NOT NULL REFERENCES entitlements(id),
    code_id TEXT NOT NULL REFERENCES subscription_codes(id),
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (entitlement_id, event_id)
);

-- Cloud GPU minutes are a separate resource from studio time. Subscriptions
-- and the monthly Buds pass get a fresh allowance per UTC calendar day; an
-- hour pass gets one lifetime allowance. `period` is 'YYYY-MM-DD' or
-- 'lifetime'.
CREATE TABLE IF NOT EXISTS cloud_usage (
    code_id TEXT NOT NULL REFERENCES subscription_codes(id),
    period TEXT NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code_id, period)
);

-- An active row reserves allowance for a live JoyAI WebSocket. Reserved
-- seconds are folded into `cloud_usage` when the session ends or is reaped.
CREATE TABLE IF NOT EXISTS cloud_sessions (
    id TEXT PRIMARY KEY,
    code_id TEXT NOT NULL REFERENCES subscription_codes(id),
    entitlement_id TEXT NOT NULL REFERENCES entitlements(id),
    device_id TEXT NOT NULL,
    period TEXT NOT NULL,
    reserved_seconds INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    ended_at TEXT
);

CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload_hash TEXT NOT NULL
);

-- Activation and checkout throttling. Stored in SQLite so a restart or a
-- second worker process cannot reset an attacker's budget.
CREATE TABLE IF NOT EXISTS rate_limit_events (
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entitlements_device
    ON entitlements(device_id);
CREATE INDEX IF NOT EXISTS idx_entitlements_code
    ON entitlements(code_id);
CREATE INDEX IF NOT EXISTS idx_usage_daily_day
    ON usage_daily(day);
CREATE INDEX IF NOT EXISTS idx_cloud_sessions_active
    ON cloud_sessions(code_id, period, status);
CREATE INDEX IF NOT EXISTS idx_rate_limit_events
    ON rate_limit_events(scope, key, at);
"""

_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


class Row:
    """A ``sqlite3.Row``-compatible wrapper for libSQL tuples."""

    __slots__ = ("_values", "_keys")

    def __init__(self, values: Any, keys: tuple[str, ...]):
        self._values = tuple(values)
        self._keys = keys

    def keys(self) -> list[str]:
        return list(self._keys)

    def __getitem__(self, key: str | int | slice) -> Any:
        if isinstance(key, str):
            try:
                index = self._keys.index(key)
            except ValueError as exc:
                raise IndexError(f"No column named {key!r}") from exc
            return self._values[index]
        return self._values[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"Row({dict(zip(self._keys, self._values))!r})"


def _is_stale_connection(exc: Exception) -> bool:
    """True for libSQL transport errors, not SQL constraint failures.

    Turso expires idle HTTP streams; the next request on the cached
    connection answers ``404 stream not found``. Connection-level breaks
    arrive as ``Hrana: api error`` messages.
    """
    lowered = str(exc).lower()
    return "stream not found" in lowered or "hrana" in lowered

def _translate_error(exc: Exception) -> Exception:
    """Map libSQL's ``ValueError`` constraint errors to ``IntegrityError``."""
    if isinstance(exc, sqlite3.IntegrityError):
        return exc
    lowered = str(exc).lower()
    if "constraint failed" in lowered or "constraint violation" in lowered:
        return sqlite3.IntegrityError(str(exc))
    return exc


def _column_keys(cursor: Any) -> tuple[str, ...]:
    description = getattr(cursor, "description", None)
    if not description:
        return ()
    return tuple(str(column[0]) for column in description)


class _LibsqlCursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor

    def execute(self, sql: str, parameters: tuple[Any, ...] | list[Any] = ()) -> "_LibsqlCursor":
        try:
            self._cursor.execute(sql, tuple(parameters))
        except Exception as exc:  # noqa: BLE001 - re-raised below
            translated = _translate_error(exc)
            if translated is exc:
                raise
            raise translated from exc
        return self

    def executemany(
        self, sql: str, parameters: list[tuple[Any, ...]] | tuple[tuple[Any, ...], ...]
    ) -> "_LibsqlCursor":
        try:
            self._cursor.executemany(sql, list(parameters))
        except Exception as exc:  # noqa: BLE001 - re-raised below
            translated = _translate_error(exc)
            if translated is exc:
                raise
            raise translated from exc
        return self

    def fetchone(self) -> Row | None:
        row = self._cursor.fetchone()
        return Row(row, _column_keys(self._cursor)) if row is not None else None

    def fetchall(self) -> list[Row]:
        rows = self._cursor.fetchall() or []
        keys = _column_keys(self._cursor)
        return [Row(row, keys) for row in rows]

    def fetchmany(self, size: int | None = None) -> list[Row]:
        rows = (
            self._cursor.fetchmany(size)
            if size is not None
            else self._cursor.fetchmany()
        ) or []
        keys = _column_keys(self._cursor)
        return [Row(row, keys) for row in rows]

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def lastrowid(self) -> int | None:
        return self._cursor.lastrowid

    @property
    def description(self) -> Any:
        return self._cursor.description

    @property
    def arraysize(self) -> int:
        return int(self._cursor.arraysize)

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        self._cursor.arraysize = value

    def close(self) -> None:
        self._cursor.close()


class _LibsqlConnection:
    """Expose the subset of ``sqlite3.Connection`` used by the service."""

    def __init__(self, connection: Any, reconnect: Any = None):
        self._connection = connection
        self._reconnect = reconnect

    def execute(
        self, sql: str, parameters: tuple[Any, ...] | list[Any] = ()
    ) -> _LibsqlCursor:
        try:
            cursor = self._connection.execute(sql, tuple(parameters))
        except Exception as exc: # noqa: BLE001 - re-raised below
            if self._retry_after_reconnect(exc):
                return _LibsqlCursor(
                    self._connection.execute(sql, tuple(parameters))
                )
            translated = _translate_error(exc)
            if translated is exc:
                raise
            raise translated from exc
        return _LibsqlCursor(cursor)

    def executemany(
        self, sql: str, parameters: list[tuple[Any, ...]] | tuple[tuple[Any, ...], ...]
    ) -> _LibsqlCursor:
        try:
            cursor = self._connection.executemany(sql, list(parameters))
        except Exception as exc: # noqa: BLE001 - re-raised below
            if self._retry_after_reconnect(exc):
                return _LibsqlCursor(
                    self._connection.executemany(sql, list(parameters))
                )
            translated = _translate_error(exc)
            if translated is exc:
                raise
            raise translated from exc
        return _LibsqlCursor(cursor)

    def executescript(self, script: str) -> None:
        _execute_script(self, script)

    def _retry_after_reconnect(self, exc: Exception) -> bool:
        """True when the driver died mid-stream and was replaced.

        Turso closes idle Hrana streams server-side; reusing the cached
        connection afterwards answers ``stream not found``. Drop it, open
        a fresh connection, and let the caller retry once. Statements
        inside an open transaction are not retried: the new connection
        would not carry the transaction, so the error surfaces instead.
        """
        if self._reconnect is None or not _is_stale_connection(exc):
            return False
        try:
            if self.in_transaction:
                return False
            self._connection = self._reconnect()
        except Exception: # noqa: BLE001 - keep the original error
            return False
        LOGGER.warning(
            "Replaced a stale remote database connection: %s", exc
        )
        return True

    def cursor(self) -> _LibsqlCursor:
        return _LibsqlCursor(self._connection.cursor())

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()

    @property
    def in_transaction(self) -> bool:
        return bool(self._connection.in_transaction)

    @property
    def isolation_level(self) -> Any:
        return self._connection.isolation_level

    def __enter__(self) -> "_LibsqlConnection":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def _sql_statements(script: str) -> list[str]:
    """Split a SQL script into complete statements.

    ``sqlite3.complete_statement`` understands quoted semicolons, comments,
    and ``BEGIN ... END`` trigger bodies, so the script can be executed one
    statement at a time without a fragile string split.
    """
    statements: list[str] = []
    buffer = ""
    for char in script:
        buffer += char
        if char != ";" or not sqlite3.complete_statement(buffer):
            continue
        statement = buffer.strip()
        if _has_sql(statement):
            statements.append(statement)
        buffer = ""

    remainder = buffer.strip()
    if _has_sql(remainder):
        statements.append(remainder)
    return statements


def _has_sql(statement: str) -> bool:
    return bool(_COMMENT_RE.sub("", statement).strip())


def _execute_script(connection: Any, script: str) -> None:
    """Run each statement separately so driver errors are never swallowed.

    ``libsql.Connection.executescript`` ignores failures internally, which
    would let a broken schema start the service with missing tables.
    """
    for statement in _sql_statements(script):
        connection.execute(statement)


def _configure_connection(connection: Any, *, remote: bool) -> None:
    try:
        connection.execute("PRAGMA foreign_keys = ON")
    except Exception:  # noqa: BLE001 - pragma support varies by backend
        LOGGER.warning("Could not enable foreign keys on the database connection")
    if not remote:
        try:
            connection.execute("PRAGMA busy_timeout = 15000")
        except Exception:  # noqa: BLE001 - sqlite3 sets this via timeout too
            LOGGER.warning("Could not set the database busy timeout")


class Database:
    def __init__(
        self,
        path: Path | str,
        *,
        remote_url: str = "",
        auth_token: str = "",
        backend: str = "sqlite",
    ):
        self.path = Path(path)
        self.remote_url = (remote_url or "").strip()
        self.auth_token = (auth_token or "").strip()
        if self.remote_url and not self.remote_url.lower().startswith(
            ("libsql://", "http://", "https://")
        ):
            raise RuntimeError(
                "TURSO_DATABASE_URL must start with libsql://, http://, or "
                "https://. A bare path would be treated as a local SQLite "
                "file and would not be durable."
            )
        self.backend = "libsql" if (self.remote_url or backend == "libsql") else "sqlite"
        self._lock = threading.RLock()
        self._remote_connection: _LibsqlConnection | None = None
        self._remote_depth = 0

    @property
    def is_remote(self) -> bool:
        return bool(self.remote_url)

    @property
    def is_libsql(self) -> bool:
        return self.backend == "libsql"

    def _open_remote(self) -> _LibsqlConnection:
        if _libsql is None:
            raise RuntimeError(
                "TURSO_DATABASE_URL is configured but the 'libsql' package is "
                "not installed. Run: pip install -r server/requirements.txt"
            )
        if not self.auth_token and not self.remote_url.lower().startswith(
            ("http://127.0.0.1", "http://localhost", "http://[::1]")
        ):
            raise RuntimeError(
                "TURSO_DATABASE_URL is configured but TURSO_AUTH_TOKEN is "
                "empty. Create one with 'turso db tokens create <database>'."
            )
        with self._lock:
            if self._remote_connection is None:
                raw = _libsql.connect(
                    self.remote_url,
                    timeout=15,
                    auth_token=self.auth_token,
                )
                connection = _LibsqlConnection(
                    raw, reconnect=self._reopen_remote
                )
                _configure_connection(connection, remote=True)
                self._remote_connection = connection
            return self._remote_connection

    def _reopen_remote(self) -> Any:
        """Discard a stale remote connection and return a fresh raw one.

        Called from the retry path in [_LibsqlConnection.execute]; the
        reentrant lock is already held by the caller.
        """
        with self._lock:
            stale = self._remote_connection
            self._remote_connection = None
            if stale is not None:
                try:
                    stale.close()
                except Exception: # noqa: BLE001 - dead connection
                    pass
            return self._open_remote()._connection

    @contextmanager
    def connect(self) -> Iterator[Any]:
        if self.is_remote:
            # One shared connection serialized by the lock. libSQL remote
            # connections are not multiplexed, and a transaction must never
            # leak into another request.
            with self._lock:
                connection = self._open_remote()
                self._remote_depth += 1
                try:
                    yield connection
                except BaseException:
                    self._remote_depth -= 1
                    if self._remote_depth == 0:
                        _rollback_quietly(connection)
                    raise
                else:
                    self._remote_depth -= 1
                    # Match sqlite3's close-on-exit behaviour: discarded
                    # uncommitted work is rolled back, not carried forward.
                    # Only the outermost context may roll back, because a
                    # nested call must not discard its caller's transaction.
                    if self._remote_depth == 0:
                        _rollback_quietly(connection)
            return

        if self.backend == "libsql":
            if _libsql is None:
                raise RuntimeError(
                    "The libsql backend was requested but the package is not "
                    "installed. Run: pip install -r server/requirements.txt"
                )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = _LibsqlConnection(_libsql.connect(str(self.path), timeout=15))
            _configure_connection(connection, remote=False)
            try:
                yield connection
            finally:
                connection.close()
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        try:
            yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        if not self.is_remote:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            _execute_script(connection, SCHEMA)
            self._migrate_device_limit(connection)
            self._migrate_usage_heartbeat(connection)
            self._migrate_receipt_sent_at(connection)
            self._migrate_usage_event_key(connection)
            # Re-create tables/indexes after a migration rebuilt them.
            _execute_script(connection, SCHEMA)
            connection.commit()
            if not self.is_remote:
                connection.execute("PRAGMA journal_mode = WAL")

    # ------------------------------------------------------------------ migrate
    def _migrate_receipt_sent_at(self, connection: Any) -> None:
        """Add receipt_sent_at column to orders for idempotent email delivery."""
        if "receipt_sent_at" in _columns(connection, "orders"):
            return
        connection.execute("ALTER TABLE orders ADD COLUMN receipt_sent_at TEXT")

    def _migrate_usage_event_key(self, connection: Any) -> None:
        """Re-key usage events per entitlement (H2).

        Older databases keyed usage_events by event_id alone, so one
        entitlement could suppress another's charges by replaying ids.
        Rebuilds the table with PRIMARY KEY (entitlement_id, event_id),
        preserving every recorded second.
        """
        sql = _table_sql(connection, "usage_events")
        if not sql or "PRIMARY KEY (entitlement_id, event_id)" in sql:
            return
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN")
            connection.execute(
                """
                CREATE TABLE usage_events_new (
                    event_id TEXT NOT NULL,
                    entitlement_id TEXT NOT NULL REFERENCES entitlements(id),
                    code_id TEXT NOT NULL REFERENCES subscription_codes(id),
                    day TEXT NOT NULL,
                    seconds INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (entitlement_id, event_id)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO usage_events_new (
                    event_id, entitlement_id, code_id, day, seconds, created_at
                )
                SELECT event_id, entitlement_id, code_id, day, seconds, created_at
                FROM usage_events
                """
            )
            connection.execute("DROP TABLE usage_events")
            connection.execute(
                "ALTER TABLE usage_events_new RENAME TO usage_events"
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    def _migrate_usage_heartbeat(self, connection: Any) -> None:
        """Add the server-side heartbeat timestamp to existing installs.

        SQLite has no `ADD COLUMN IF NOT EXISTS`, so the column list is checked
        first. Older databases simply start with no previous heartbeat.
        """
        if "last_usage_at" in _columns(connection, "entitlements"):
            return
        connection.execute(
            "ALTER TABLE entitlements ADD COLUMN last_usage_at TEXT"
        )

    def _migrate_device_limit(self, connection: Any) -> None:
        """Move pre-multi-device databases to the shared-subscription schema.

        Early builds stored exactly one entitlement per code (`code_id UNIQUE`)
        and counted usage per entitlement. Both assumptions are wrong for
        multi-device plans, so those tables are rebuilt. Orders and issued
        codes are preserved; per-device usage counters are intentionally reset
        because they cannot be attributed to a shared pool.
        """
        entitlements_sql = _table_sql(connection, "entitlements")
        usage_columns = _columns(connection, "usage_daily")

        needs_entitlement_rebuild = bool(
            entitlements_sql and "code_id TEXT NOT NULL UNIQUE" in entitlements_sql
        )
        needs_usage_rebuild = bool(
            usage_columns and "code_id" not in usage_columns
        )
        if not needs_entitlement_rebuild and not needs_usage_rebuild:
            return

        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN")
            if needs_usage_rebuild:
                connection.execute("DROP TABLE IF EXISTS usage_events")
                connection.execute("DROP TABLE IF EXISTS usage_daily")
            if needs_entitlement_rebuild:
                connection.execute(
                    """
                    CREATE TABLE entitlements_new (
                        id TEXT PRIMARY KEY,
                        code_id TEXT NOT NULL REFERENCES subscription_codes(id),
                        order_id TEXT NOT NULL REFERENCES orders(id),
                        plan_id TEXT NOT NULL,
                        term TEXT NOT NULL,
                        device_id TEXT NOT NULL,
                        device_name TEXT,
                        starts_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TEXT NOT NULL,
                        UNIQUE (code_id, device_id)
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO entitlements_new (
                        id, code_id, order_id, plan_id, term, device_id,
                        device_name, starts_at, expires_at, status, created_at
                    )
                    SELECT
                        id, code_id, order_id, plan_id, term, device_id,
                        device_name, starts_at, expires_at, status, created_at
                    FROM entitlements
                    """
                )
                connection.execute("DROP TABLE entitlements")
                connection.execute(
                    "ALTER TABLE entitlements_new RENAME TO entitlements"
                )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")


def _rollback_quietly(connection: Any) -> None:
    try:
        if connection.in_transaction:
            connection.rollback()
    except Exception:  # noqa: BLE001 - best effort during cleanup
        LOGGER.debug("Could not roll back the database connection", exc_info=True)


def _table_sql(connection: Any, table: str) -> str | None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return str(row["sql"]) if row and row["sql"] else None


def _columns(connection: Any, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}
