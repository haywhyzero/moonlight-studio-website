"""Tests for the SQLite/libSQL database abstraction.

The libSQL tests use a local file, so they exercise the same adapter the
remote Turso backend uses without requiring cloud credentials.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    from server import db as db_module
    from server.config import Settings
    from server.db import Database, Row
    from server.payments import PaymentVerification
    from server.service import LicenseService
except ModuleNotFoundError:
    import db as db_module
    from config import Settings
    from db import Database, Row
    from payments import PaymentVerification
    from service import LicenseService


class SqlScriptTest(unittest.TestCase):
    def test_splitter_ignores_semicolons_in_strings_and_comments(self) -> None:
        script = """
        -- a comment; with a semicolon
        CREATE TABLE t (id TEXT, note TEXT);
        /* block; comment */
        INSERT INTO t VALUES ('a;b', 'it''s; fine');
        """
        statements = db_module._sql_statements(script)
        self.assertEqual(len(statements), 2)
        self.assertIn("CREATE TABLE", statements[0])
        self.assertIn("INSERT INTO", statements[1])

    def test_splitter_keeps_trigger_bodies_together(self) -> None:
        script = """
        CREATE TABLE t (id INTEGER);
        CREATE TRIGGER tr AFTER INSERT ON t BEGIN
          UPDATE t SET id = id;
        END;
        INSERT INTO t VALUES (1);
        """
        statements = db_module._sql_statements(script)
        self.assertEqual(len(statements), 3)
        self.assertIn("CREATE TRIGGER", statements[1])
        self.assertIn("INSERT INTO", statements[2])

    def test_comment_only_script_is_empty(self) -> None:
        self.assertEqual(
            db_module._sql_statements("-- only a comment; here\n"), []
        )


class _FakeCursor:
    description = None
    rowcount = 0
    lastrowid = 1
    arraysize = 1

    def execute(self, sql: str, parameters: object = ()) -> "_FakeCursor":
        return self

    def executemany(self, sql: str, parameters: object) -> "_FakeCursor":
        return self

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[object]:
        return []

    def fetchmany(self, size: int | None = None) -> list[object]:
        return []

    def close(self) -> None:
        pass


class _FakeRemoteConnection:
    def __init__(self) -> None:
        self.in_transaction = False
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.fail_on_insert = False

    def execute(self, sql: str, parameters: object = ()) -> _FakeCursor:
        statement = sql.strip().upper()
        if self.fail_on_insert and statement.startswith("INSERT"):
            raise ValueError("UNIQUE constraint failed: webhook_events.event_id")
        if statement.startswith("BEGIN"):
            self.in_transaction = True
        elif statement == "COMMIT":
            self.commits += 1
            self.in_transaction = False
        elif statement == "ROLLBACK":
            self.rollbacks += 1
            self.in_transaction = False
        return _FakeCursor()

    def executemany(self, sql: str, parameters: object) -> _FakeCursor:
        return _FakeCursor()

    def cursor(self) -> _FakeCursor:
        return _FakeCursor()

    def commit(self) -> None:
        self.commits += 1
        self.in_transaction = False

    def rollback(self) -> None:
        self.rollbacks += 1
        self.in_transaction = False

    def close(self) -> None:
        self.closed = True

    @property
    def isolation_level(self) -> str:
        return "DEFERRED"


class RemoteConnectionTest(unittest.TestCase):
    def _database(self, raw: _FakeRemoteConnection) -> tuple[Database, mock.Mock]:
        fake_module = types.SimpleNamespace(
            connect=mock.Mock(return_value=raw)
        )
        patcher = mock.patch.object(db_module, "_libsql", fake_module)
        self.addCleanup(patcher.stop)
        patcher.start()
        database = Database(
            "unused.sqlite3",
            remote_url="libsql://example.turso.io",
            auth_token="token",
        )
        return database, fake_module.connect

    def test_remote_connection_is_reused_and_uncommitted_work_rolls_back(self) -> None:
        raw = _FakeRemoteConnection()
        database, connect = self._database(raw)

        self.assertTrue(database.is_remote)
        with database.connect() as first:
            first.execute("BEGIN IMMEDIATE")
            first.execute(
                "INSERT INTO webhook_events VALUES (?, ?, ?, ?)",
                ("evt-1", "mock", "now", "hash"),
            )
            self.assertTrue(first.in_transaction)

        self.assertFalse(raw.in_transaction)
        self.assertEqual(raw.rollbacks, 1)

        with database.connect() as second:
            self.assertIs(second, first)
        self.assertEqual(connect.call_count, 1)
        self.assertFalse(raw.closed)

    def test_nested_remote_context_keeps_the_outer_transaction(self) -> None:
        raw = _FakeRemoteConnection()
        database, _ = self._database(raw)

        with database.connect() as outer:
            outer.execute("BEGIN IMMEDIATE")
            with database.connect() as inner:
                self.assertIs(inner, outer)
            self.assertTrue(outer.in_transaction)
            self.assertEqual(raw.rollbacks, 0)

        self.assertFalse(raw.in_transaction)
        self.assertEqual(raw.rollbacks, 1)

    def test_remote_constraint_error_becomes_integrity_error(self) -> None:
        raw = _FakeRemoteConnection()
        raw.fail_on_insert = True
        database, _ = self._database(raw)

        with database.connect() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO webhook_events VALUES (?, ?, ?, ?)",
                    ("evt-1", "mock", "now", "hash"),
                )

class _FlakyRemoteConnection(_FakeRemoteConnection):
    """Raises a Turso stale-stream error on the first real query."""

    def __init__(self) -> None:
        super().__init__()
        self.raised = False

    def execute(self, sql: str, parameters: object = ()) -> _FakeCursor:
        statement = sql.strip().upper()
        if (
            not self.raised
            and not statement.startswith("PRAGMA")
            and not statement.startswith("BEGIN")
        ):
            self.raised = True
            raise ValueError(
                "Hrana: `api error: `status=404 Not Found, "
                'body={"error":"stream not found: e5a504f7:19205aa6"}``"',
            )
        return super().execute(sql, parameters)

    def test_stale_remote_connection_is_replaced_and_retried(self) -> None:
        stale = _FlakyRemoteConnection()
        fresh = _FakeRemoteConnection()
        fake_module = types.SimpleNamespace(
            connect=mock.Mock(side_effect=[stale, fresh])
        )
        patcher = mock.patch.object(db_module, "_libsql", fake_module)
        self.addCleanup(patcher.stop)
        patcher.start()
        database = Database(
            "unused.sqlite3",
            remote_url="libsql://example.turso.io",
            auth_token="token",
        )

        with database.connect() as connection:
            connection.execute("SELECT id FROM entitlements WHERE id = ?", ("e1",))

        self.assertEqual(fake_module.connect.call_count, 2)
        self.assertTrue(stale.closed)
        self.assertFalse(fresh.closed)

    def test_stale_error_inside_transaction_is_not_retried(self) -> None:
        stale = _FlakyRemoteConnection()
        fresh = _FakeRemoteConnection()
        fake_module = types.SimpleNamespace(
            connect=mock.Mock(side_effect=[stale, fresh])
        )
        patcher = mock.patch.object(db_module, "_libsql", fake_module)
        self.addCleanup(patcher.stop)
        patcher.start()
        database = Database(
            "unused.sqlite3",
            remote_url="libsql://example.turso.io",
            auth_token="token",
        )

        with database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(ValueError):
                connection.execute("SELECT id FROM entitlements")

        self.assertEqual(fake_module.connect.call_count, 1)
        self.assertFalse(stale.closed)

    def test_remote_block_requiring_auth_token(self) -> None:
        settings = Settings(
            database_path=Path("unused.sqlite3"),
            turso_database_url="libsql://example.turso.io",
        )
        with self.assertRaises(RuntimeError):
            settings.validate_for_startup()

    def test_remote_database_rejects_a_bare_path(self) -> None:
        with self.assertRaises(RuntimeError):
            Database(
                "unused.sqlite3",
                remote_url="moonlight-studio",
                auth_token="token",
            )

    def test_remote_database_requires_an_auth_token(self) -> None:
        database = Database(
            "unused.sqlite3",
            remote_url="libsql://example.turso.io",
        )
        with self.assertRaises(RuntimeError):
            with database.connect():
                pass

    def test_production_accepts_turso_with_a_token(self) -> None:
        settings = Settings(
            database_path=Path("unused.sqlite3"),
            turso_database_url="libsql://example.turso.io",
            turso_auth_token="token",
            payment_provider="paystack",
            paystack_secret_key="sk_test",
            public_base_url="https://license.example.com",
            license_secret="a-real-production-secret",
        )
        settings.validate_for_startup()

    def test_settings_read_turso_and_libsql_aliases(self) -> None:
        environment = {
            "TURSO_DATABASE_URL": "",
            "TURSO_AUTH_TOKEN": "",
            "LIBSQL_URL": "libsql://alias.turso.io",
            "LIBSQL_AUTH_TOKEN": "alias-token",
        }
        with mock.patch.dict(os.environ, environment):
            settings = Settings.from_env()
        self.assertEqual(settings.turso_database_url, "libsql://alias.turso.io")
        self.assertEqual(settings.turso_auth_token, "alias-token")
        self.assertTrue(settings.uses_remote_database)


@unittest.skipUnless(db_module._libsql is not None, "libsql package not installed")
class LibsqlDatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "libsql.sqlite3"
        self.database = Database(self.path, backend="libsql")
        self.database.initialize()
        self.settings = Settings(
            database_path=self.path,
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="mock",
            public_base_url="http://testserver",
            max_usage_delta_seconds=3600,
        )
        self.service = LicenseService(self.database, self.settings)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_rows_transactions_and_constraints(self) -> None:
        with self.database.connect() as connection:
            cursor = connection.execute(
                "INSERT INTO webhook_events VALUES (?, ?, ?, ?)",
                ("evt-1", "mock", "now", "hash"),
            )
            self.assertEqual(cursor.rowcount, 1)

            row = connection.execute(
                "SELECT event_id, provider FROM webhook_events"
            ).fetchone()
            self.assertIsInstance(row, Row)
            self.assertEqual(row["event_id"], "evt-1")
            self.assertEqual(row[1], "mock")
            self.assertEqual(row.keys(), ["event_id", "provider"])
            connection.commit()

            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO webhook_events VALUES (?, ?, ?, ?)",
                ("evt-2", "mock", "now", "hash"),
            )
            connection.rollback()

        with self.database.connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) AS count FROM webhook_events"
            ).fetchone()
            self.assertEqual(count["count"], 1)

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO webhook_events VALUES (?, ?, ?, ?)",
                    ("evt-1", "mock", "now", "hash"),
                )

    def test_service_flow_on_libsql_backend(self) -> None:
        order, _ = self.service.create_order(
            plan_id="starter",
            term="monthly",
            email="buyer@example.com",
            provider="mock",
        )
        self.service.mark_paid(
            PaymentVerification(
                success=True,
                reference=order["reference"],
                amount_kobo=0,
                currency=order["currency"],
                event_id="evt-paid",
                raw={},
            ),
            provider_name="mock",
        )
        paid = self.service.get_order(order["reference"])
        self.assertIsNotNone(paid)
        code = self.service.code_for_order(paid)

        activation = self.service.activate(
            code=code, device_id="device-a", device_name="Desktop"
        )
        self.assertTrue(activation["token"])

        usage = self.service.record_usage(
            token=activation["token"],
            device_id="device-a",
            event_id="evt-usage",
            seconds=60,
        )
        self.assertGreaterEqual(usage["usedSeconds"], 60)

        refreshed = self.service.refresh(
            token=activation["token"], device_id="device-a"
        )
        self.assertEqual(
            refreshed["entitlement"]["id"], activation["entitlement"]["id"]
        )

        removed = self.service.deactivate(
            token=activation["token"], device_id="device-a"
        )
        self.assertTrue(removed["ok"])
        self.assertEqual(removed["status"], "removed")


if __name__ == "__main__":
    unittest.main()
