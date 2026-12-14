"""Tests for the license service. Run from the repository root:

    .\.venv\Scripts\python.exe -m unittest discover -s server/tests
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

try:
    from server.config import Settings
    from server.db import Database
    from server.payments import PaymentVerification
    from server.plans import add_months, get_plan
    from server.security import iso, parse_iso, utcnow
    from server.service import LicenseError, LicenseService
except ModuleNotFoundError:
    from config import Settings
    from db import Database
    from payments import PaymentVerification
    from plans import add_months, get_plan
    from security import iso, parse_iso, utcnow
    from service import LicenseError, LicenseService


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            database_path=Path(self.temp.name) / "test.sqlite3",
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="mock",
            public_base_url="http://testserver",
            max_usage_delta_seconds=3600,
        )
        self.database = Database(self.settings.database_path)
        self.database.initialize()
        self.service = LicenseService(self.database, self.settings)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _paid_order(self, plan_id: str = "starter", term: str = "monthly"):
        order, claim = self.service.create_order(
            plan_id=plan_id,
            term=term,
            email="buyer@example.com",
            provider="mock",
        )
        self.service.mark_paid(
            PaymentVerification(
                success=True,
                reference=order["reference"],
                amount_kobo=0,
                currency=order["currency"],
                event_id="evt-1",
                raw={},
            ),
            provider_name="mock",
        )
        return self.service.get_order(order["reference"]), claim

    def test_purchase_activation_and_same_device_retry(self) -> None:
        order, _ = self._paid_order()
        code = self.service.code_for_order(order)
        first = self.service.activate(
            code=code, device_id="device-a", device_name="Desktop"
        )
        self.assertEqual(first["entitlement"]["planId"], "starter")
        self.assertEqual(first["entitlement"]["dailyHours"], 2)
        self.assertTrue(first["token"])

        again = self.service.activate(
            code=code, device_id="device-a", device_name="Desktop"
        )
        self.assertEqual(again["entitlement"]["id"], first["entitlement"]["id"])

        with self.assertRaises(LicenseError) as raised:
            self.service.activate(code=code, device_id="device-b")
        self.assertEqual(raised.exception.code, "device_limit")

    def test_paid_order_heals_a_missing_code_row(self) -> None:
        order, _ = self._paid_order()
        with self.database.connect() as connection:
            connection.execute(
                "DELETE FROM subscription_codes WHERE order_id = ?", (order["id"],)
            )
            connection.commit()

        healed = self.service.verify_and_fulfill(
            reference=order["reference"], provider_name="mock"
        )
        self.assertEqual(healed["status"], "paid")

        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM subscription_codes WHERE order_id = ?",
                (order["id"],),
            ).fetchone()
        self.assertIsNotNone(row)

        activation = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        self.assertTrue(activation["token"])

    def _backdate_order(self, reference: str, days: int) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE orders SET created_at = ? WHERE reference = ?",
                (iso(utcnow() - timedelta(days=days)), reference),
            )
            connection.commit()

    def test_purge_stale_pending_orders_deletes_only_old_unpaid(self) -> None:
        stale, _ = self.service.create_order(
            plan_id="starter", term="monthly",
            email="stale@example.com", provider="mock",
        )
        self._backdate_order(stale["reference"], days=30)
        fresh, _ = self.service.create_order(
            plan_id="starter", term="monthly",
            email="fresh@example.com", provider="mock",
        )
        paid, _ = self._paid_order()
        self._backdate_order(paid["reference"], days=30)

        deleted = self.service.purge_stale_pending_orders()

        self.assertEqual(deleted, 1)
        self.assertIsNone(self.service.get_order(stale["reference"]))
        self.assertIsNotNone(self.service.get_order(fresh["reference"]))
        paid_after = self.service.get_order(paid["reference"])
        self.assertIsNotNone(paid_after)
        self.assertEqual(paid_after["status"], "paid")

    def test_purge_stale_pending_orders_respects_retention_and_disable(self) -> None:
        order, _ = self.service.create_order(
            plan_id="starter", term="monthly",
            email="buyer@example.com", provider="mock",
        )
        self._backdate_order(order["reference"], days=10)
        # Within a 14-day retention window: kept.
        self.assertEqual(
            self.service.purge_stale_pending_orders(retention_days=14), 0
        )
        self.assertIsNotNone(self.service.get_order(order["reference"]))
        # Non-positive retention disables the purge entirely.
        self.assertEqual(
            self.service.purge_stale_pending_orders(retention_days=0), 0
        )
        self.assertIsNotNone(self.service.get_order(order["reference"]))
        # Shorter retention catches it up.
        self.assertEqual(
            self.service.purge_stale_pending_orders(retention_days=7), 1
        )
        self.assertIsNone(self.service.get_order(order["reference"]))

    def test_creator_code_activates_two_devices_with_shared_usage(self) -> None:
        order, _ = self._paid_order(plan_id="creator", term="monthly")
        code = self.service.code_for_order(order)
        first = self.service.activate(code=code, device_id="device-a")
        second = self.service.activate(code=code, device_id="device-b")
        self.assertEqual(first["entitlement"]["expiresAt"], second["entitlement"]["expiresAt"])
        self.assertEqual(second["entitlement"]["devicesUsed"], 2)

        with self.assertRaises(LicenseError) as raised:
            self.service.activate(code=code, device_id="device-c")
        self.assertEqual(raised.exception.code, "device_limit")

        # The daily pool is shared by the subscription, not per device.
        used_a = self.service.record_usage(
            token=first["token"],
            device_id="device-a",
            event_id="a-1",
            seconds=3600,
        )
        self.assertEqual(used_a["usedSeconds"], 3600)
        used_b = self.service.record_usage(
            token=second["token"],
            device_id="device-b",
            event_id="b-1",
            seconds=60,
        )
        self.assertEqual(used_b["usedSeconds"], 3660)
        self.assertEqual(used_b["remainingSeconds"], 4 * 3600 - 3660)

    def test_deactivating_a_device_frees_its_slot(self) -> None:
        order, _ = self._paid_order(plan_id="studio", term="monthly")
        code = self.service.code_for_order(order)
        tokens = {}
        for name in ("device-a", "device-b", "device-c"):
            tokens[name] = self.service.activate(code=code, device_id=name)["token"]
        with self.assertRaises(LicenseError) as raised:
            self.service.activate(code=code, device_id="device-d")
        self.assertEqual(raised.exception.code, "device_limit")

        removed = self.service.deactivate(
            token=tokens["device-b"], device_id="device-b"
        )
        self.assertEqual(removed["status"], "removed")
        replacement = self.service.activate(code=code, device_id="device-d")
        self.assertEqual(replacement["entitlement"]["devicesUsed"], 3)
        with self.assertRaises(LicenseError) as revoked:
            self.service.refresh(token=tokens["device-b"], device_id="device-b")
        self.assertEqual(revoked.exception.code, "revoked")

    def test_removed_device_can_rejoin_while_a_slot_is_free(self) -> None:
        order, _ = self._paid_order(plan_id="creator", term="monthly")
        code = self.service.code_for_order(order)
        first = self.service.activate(code=code, device_id="device-a")
        self.service.activate(code=code, device_id="device-b")

        self.service.deactivate(token=first["token"], device_id="device-a")
        rejoined = self.service.activate(code=code, device_id="device-a")
        self.assertEqual(rejoined["entitlement"]["devicesUsed"], 2)
        refreshed = self.service.refresh(
            token=rejoined["token"], device_id="device-a"
        )
        self.assertEqual(refreshed["entitlement"]["status"], "active")

        # Once both slots are taken by other machines, the removed device
        # must free one again before it can rejoin.
        self.service.deactivate(token=rejoined["token"], device_id="device-a")
        self.service.activate(code=code, device_id="device-c")
        with self.assertRaises(LicenseError) as raised:
            self.service.activate(code=code, device_id="device-a")
        self.assertEqual(raised.exception.code, "device_limit")

    def test_invalid_code_is_rejected(self) -> None:
        with self.assertRaises(LicenseError) as raised:
            self.service.activate(code="ML-AAAA-BBBB-CCCC", device_id="device-a")
        self.assertEqual(raised.exception.code, "unknown_code")

    def test_daily_usage_is_capped_and_idempotent(self) -> None:
        order, _ = self._paid_order()
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        token = activated["token"]

        first = self.service.record_usage(
            token=token, device_id="device-a", event_id="e1", seconds=3600
        )
        self.assertEqual(first["usedSeconds"], 3600)
        self.assertEqual(first["remainingSeconds"], 3600)

        duplicate = self.service.record_usage(
            token=token, device_id="device-a", event_id="e1", seconds=3600
        )
        self.assertEqual(duplicate["usedSeconds"], 3600)

        second = self.service.record_usage(
            token=token, device_id="device-a", event_id="e2", seconds=3600
        )
        self.assertEqual(second["remainingSeconds"], 0)

        overflow = self.service.record_usage(
            token=token, device_id="device-a", event_id="e3", seconds=60
        )
        self.assertEqual(overflow["usedSeconds"], 7260)
        self.assertEqual(overflow["remainingSeconds"], 0)

    def test_usage_rejects_a_different_device(self) -> None:
        order, _ = self._paid_order()
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        with self.assertRaises(LicenseError) as raised:
            self.service.record_usage(
                token=activated["token"],
                device_id="device-b",
                event_id="e1",
                seconds=60,
            )
        self.assertEqual(raised.exception.code, "device_mismatch")

    def test_expired_entitlement_rejects_usage(self) -> None:
        order, _ = self._paid_order()
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE entitlements SET expires_at = ? WHERE id = ?",
                (
                    iso(utcnow() - timedelta(minutes=1)),
                    activated["entitlement"]["id"],
                ),
            )
            connection.commit()
        with self.assertRaises(LicenseError) as raised:
            self.service.record_usage(
                token=activated["token"],
                device_id="device-a",
                event_id="e1",
                seconds=60,
            )
        self.assertEqual(raised.exception.code, "expired")

    def test_revoked_entitlement_cannot_refresh(self) -> None:
        order, _ = self._paid_order()
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE entitlements SET status = 'revoked' WHERE id = ?",
                (activated["entitlement"]["id"],),
            )
            connection.commit()
        with self.assertRaises(LicenseError) as raised:
            self.service.refresh(
                token=activated["token"], device_id="device-a"
            )
        self.assertEqual(raised.exception.code, "revoked")

    def test_underpayment_is_rejected(self) -> None:
        order, _ = self.service.create_order(
            plan_id="creator",
            term="monthly",
            email="buyer@example.com",
            provider="mock",
        )
        with self.assertRaises(LicenseError) as raised:
            self.service.mark_paid(
                PaymentVerification(
                    success=True,
                    reference=order["reference"],
                    amount_kobo=1,
                    currency="NGN",
                    event_id="evt",
                    raw={},
                ),
                provider_name="mock",
            )
        self.assertEqual(raised.exception.code, "amount_mismatch")

    def test_longer_terms_are_discounted(self) -> None:
        service_plans = {plan["id"]: plan for plan in self.service.plan_payloads()}
        for plan in service_plans.values():
            self.assertGreaterEqual(plan["monthlyPriceKobo"], 150_000 * 100)
        creator = service_plans["creator"]
        monthly = creator["terms"]["monthly"]["priceKobo"]
        six = creator["terms"]["six_months"]["priceKobo"]
        yearly = creator["terms"]["yearly"]["priceKobo"]
        self.assertLess(six, monthly * 6)
        self.assertLess(yearly, monthly * 12)
        self.assertEqual(six, ((monthly * 6 * 85 + 5_000) // 10_000) * 100)
        self.assertEqual(yearly, ((monthly * 12 * 75 + 5_000) // 10_000) * 100)
        self.assertEqual(monthly, 300_000 * 100)

    def test_plan_cloud_allowances_are_daily_minutes(self) -> None:
        self.assertEqual(get_plan("starter").cloud_minutes, 30)
        self.assertEqual(get_plan("creator").cloud_minutes, 60)
        self.assertEqual(get_plan("studio").cloud_minutes, 120)

    def test_buds_monthly_plan_price_duration_and_weekly_limits(self) -> None:
        plan = get_plan("bud_month")
        self.assertIsNotNone(plan)
        self.assertEqual(plan.name, "Monthly Pass")
        self.assertEqual(plan.monthly_price_kobo, 7_000_000)
        self.assertEqual(plan.duration_days, 30)
        self.assertEqual(plan.weekly_hours, 2)
        self.assertEqual(plan.daily_hours, 2)
        self.assertEqual(plan.cloud_minutes, 10)
        self.assertEqual(plan.max_devices, 1)
        self.assertEqual((plan.max_width, plan.max_height, plan.max_fps), (1920, 1080, 30))

        public_ids = {p["id"] for p in self.service.plan_payloads()}
        buds_ids = {
            p["id"] for p in self.service.plan_payloads(include_single_use=True)
        }
        self.assertNotIn("bud_month", public_ids)
        self.assertIn("bud_month", buds_ids)

        order, _ = self._paid_order(plan_id="bud_month", term="single_use")
        self.assertEqual(order["amount_kobo"], 7_000_000)
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        starts = parse_iso(activated["entitlement"]["startsAt"])
        expires = parse_iso(activated["entitlement"]["expiresAt"])
        self.assertEqual(expires - starts, timedelta(days=30))
        self.assertEqual(activated["usage"]["remainingSeconds"], 2 * 3600)

        started = self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="bud-month-session",
        )
        self.assertEqual(started["limitSeconds"], 10 * 60)

    def test_buds_glow_pass_has_no_cloud_usage(self) -> None:
        plan = get_plan("bud_glow")
        self.assertIsNotNone(plan)
        self.assertEqual(plan.cloud_minutes, 0)
        self.assertIn("Local engines only - no cloud GPU usage", plan.features)

        order, _ = self._paid_order(plan_id="bud_glow", term="single_use")
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        with self.assertRaises(LicenseError) as raised:
            self.service.start_cloud_session(
                token=activated["token"],
                device_id="device-a",
                session_id="glow-session",
            )
        self.assertEqual(raised.exception.code, "cloud_not_included")

    def test_add_months_clamps_end_of_month(self) -> None:
        start = utcnow().replace(
            year=2026, month=1, day=31, hour=10, minute=0, second=0, microsecond=0
        )
        self.assertEqual(add_months(start, 1).day, 28)
        self.assertEqual(add_months(start, 12).day, 31)

    def test_support_revocation_is_not_undoable_by_deactivate(self) -> None:
        order, _ = self._paid_order()
        code = self.service.code_for_order(order)
        activated = self.service.activate(code=code, device_id="device-a")
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE entitlements SET status = 'revoked' WHERE id = ?",
                (activated["entitlement"]["id"],),
            )
            connection.commit()

        with self.assertRaises(LicenseError) as raised:
            self.service.deactivate(
                token=activated["token"], device_id="device-a"
            )
        self.assertEqual(raised.exception.code, "revoked")

        # The slot must stay blocked; a revoked row cannot be turned into a
        # removable row and then rejoined with the same token.
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT status FROM entitlements WHERE id = ?",
                (activated["entitlement"]["id"],),
            ).fetchone()
        self.assertEqual(row["status"], "revoked")
        with self.assertRaises(LicenseError) as rejoined:
            self.service.activate(code=code, device_id="device-a")
        self.assertEqual(rejoined.exception.code, "revoked")

    def test_server_heartbeat_charges_a_zero_report(self) -> None:
        order, _ = self._paid_order()
        activated = self.service.activate(
            code=self.service.code_for_order(order), device_id="device-a"
        )
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE entitlements SET last_usage_at = ? WHERE id = ?",
                (
                    iso(utcnow() - timedelta(seconds=90)),
                    activated["entitlement"]["id"],
                ),
            )
            connection.commit()

        # A modified client that under-reports still gets charged for the
        # wall-clock gap between its heartbeats.
        usage = self.service.record_usage(
            token=activated["token"],
            device_id="device-a",
            event_id="under-reported",
            seconds=0,
        )
        self.assertGreaterEqual(usage["usedSeconds"], 89)
        self.assertLessEqual(usage["usedSeconds"], 92)

    def test_rate_limit_is_persistent(self) -> None:
        self.service.check_rate_limit(scope="test", key="caller", limit=2)
        self.service.check_rate_limit(scope="test", key="caller", limit=2)
        with self.assertRaises(LicenseError) as raised:
            self.service.check_rate_limit(scope="test", key="caller", limit=2)
        self.assertEqual(raised.exception.code, "rate_limited")

    def test_checkout_rate_limit_does_not_block_other_callers(self) -> None:
        self.service.check_rate_limit(scope="test", key="a", limit=1)
        self.service.check_rate_limit(scope="test", key="b", limit=1)
        with self.assertRaises(LicenseError):
            self.service.check_rate_limit(scope="test", key="a", limit=1)

    # ---------------------------------------------------------- cloud minutes
    def _activate(self, plan_id: str, device_id: str = "device-a"):
        order, _ = self._paid_order(plan_id=plan_id)
        return self.service.activate(
            code=self.service.code_for_order(order), device_id=device_id
        )

    def _age_session(self, session_id: str, seconds: int) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE cloud_sessions SET last_seen_at = ? WHERE id = ?",
                (iso(utcnow() - timedelta(seconds=seconds)), session_id),
            )
            connection.commit()

    def _cloud_columns(self) -> dict[str, int]:
        with self.database.connect() as connection:
            used = connection.execute(
                "SELECT COALESCE(SUM(seconds), 0) AS total FROM cloud_usage"
            ).fetchone()["total"]
            reserved = connection.execute(
                "SELECT COALESCE(SUM(reserved_seconds), 0) AS total "
                "FROM cloud_sessions WHERE status = 'active'"
            ).fetchone()["total"]
        return {"used": int(used), "reserved": int(reserved)}

    def test_starter_plan_gets_thirty_cloud_minutes_per_day(self) -> None:
        activated = self._activate("starter")
        started = self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        self.assertTrue(started["active"])
        self.assertEqual(started["limitSeconds"], 30 * 60)
        self.assertEqual(started["remainingSeconds"], 30 * 60)
        self.assertEqual(started["period"], utcnow().date().isoformat())

    def test_studio_plan_gets_two_cloud_hours_per_day(self) -> None:
        activated = self._activate("studio")
        started = self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="studio-session",
        )
        self.assertEqual(started["limitSeconds"], 120 * 60)

    def test_cloud_allowance_resets_on_the_next_utc_day(self) -> None:
        activated = self._activate("creator")
        self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="daily",
        )
        self._age_session("daily", 90)
        self.service.heartbeat_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="daily",
        )
        self.service.end_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="daily",
        )
        before = self.service.validate_gateway_entitlement(
            token=activated["token"], device_id="device-a"
        )
        self.assertEqual(before["usedSeconds"], 90)
        self.assertEqual(before["remainingSeconds"], 60 * 60 - 90)

        # Move the committed row to a previous day, as if the clock advanced.
        with self.database.connect() as connection:
            entitlement = connection.execute(
                "SELECT code_id FROM entitlements WHERE id = ?",
                (activated["entitlement"]["id"],),
            ).fetchone()
            connection.execute(
                "UPDATE cloud_usage SET period = ? WHERE code_id = ?",
                ("2000-01-01", entitlement["code_id"]),
            )
            connection.commit()

        after = self.service.validate_gateway_entitlement(
            token=activated["token"], device_id="device-a"
        )
        self.assertEqual(after["period"], utcnow().date().isoformat())
        self.assertEqual(after["usedSeconds"], 0)
        self.assertEqual(after["remainingSeconds"], 60 * 60)

    def test_cloud_session_reserves_charges_and_commits_once(self) -> None:
        activated = self._activate("creator")
        started = self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        self.assertTrue(started["active"])
        self.assertEqual(started["limitSeconds"], 60 * 60)
        self.assertEqual(started["remainingSeconds"], 60 * 60)

        self._age_session("session-1", 90)
        heartbeat = self.service.heartbeat_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        self.assertEqual(heartbeat["reservedSeconds"], 90)
        self.assertEqual(heartbeat["usedSeconds"], 0)
        self.assertEqual(heartbeat["remainingSeconds"], 60 * 60 - 90)

        ended = self.service.end_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        self.assertFalse(ended["active"])
        self.assertEqual(ended["usedSeconds"], 90)
        self.assertEqual(ended["remainingSeconds"], 60 * 60 - 90)
        self.assertEqual(self._cloud_columns(), {"used": 90, "reserved": 0})

        # Ending again (a retried request) must not charge the 90 seconds twice.
        again = self.service.end_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        self.assertEqual(again["usedSeconds"], 90)
        self.assertEqual(self._cloud_columns(), {"used": 90, "reserved": 0})

    def test_cloud_session_start_is_idempotent_for_the_same_device(self) -> None:
        activated = self._activate("creator")
        first = self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        second = self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="session-1",
        )
        self.assertEqual(first["sessionId"], second["sessionId"])
        self.assertEqual(self._cloud_columns()["reserved"], 0)

    def test_cloud_session_id_cannot_be_stolen_by_another_device(self) -> None:
        order, _ = self._paid_order(plan_id="creator")
        code = self.service.code_for_order(order)
        first = self.service.activate(code=code, device_id="device-a")
        second = self.service.activate(code=code, device_id="device-b")
        self.service.start_cloud_session(
            token=first["token"],
            device_id="device-a",
            session_id="shared-id",
        )
        with self.assertRaises(LicenseError) as raised:
            self.service.start_cloud_session(
                token=second["token"],
                device_id="device-b",
                session_id="shared-id",
            )
        self.assertEqual(raised.exception.code, "session_conflict")

    def _set_session_reserved(self, session_id: str, seconds: int) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE cloud_sessions SET reserved_seconds = ?, last_seen_at = ? "
                "WHERE id = ?",
                (seconds, iso(utcnow()), session_id),
            )
            connection.commit()

    def test_concurrent_cloud_sessions_cannot_overspend(self) -> None:
        order, _ = self._paid_order(plan_id="creator")
        code = self.service.code_for_order(order)
        first = self.service.activate(code=code, device_id="device-a")
        second = self.service.activate(code=code, device_id="device-b")
        self.service.start_cloud_session(
            token=first["token"], device_id="device-a", session_id="a"
        )
        self.service.start_cloud_session(
            token=second["token"], device_id="device-b", session_id="b"
        )

        # Session A has already reserved all but 100 seconds of the daily
        # allowance. Session B's next heartbeat may only take the remainder.
        self._set_session_reserved("a", 3500)
        self._age_session("b", 100)
        charge_b = self.service.heartbeat_cloud_session(
            token=second["token"], device_id="device-b", session_id="b"
        )
        self.assertEqual(charge_b["reservedSeconds"], 3600)
        self.assertTrue(charge_b["exhausted"])
        self.assertEqual(
            charge_b["usedSeconds"] + charge_b["reservedSeconds"], 60 * 60
        )
        self.assertEqual(charge_b["remainingSeconds"], 0)
        self.assertEqual(self._cloud_columns(), {"used": 0, "reserved": 3600})

        self.service.end_cloud_session(
            token=first["token"], device_id="device-a", session_id="a"
        )
        self.service.end_cloud_session(
            token=second["token"], device_id="device-b", session_id="b"
        )
        self.assertEqual(self._cloud_columns(), {"used": 3600, "reserved": 0})

        with self.assertRaises(LicenseError) as raised:
            self.service.start_cloud_session(
                token=first["token"], device_id="device-a", session_id="later"
            )
        self.assertEqual(raised.exception.code, "cloud_exhausted")

    def test_stale_cloud_session_is_reaped_and_committed_once(self) -> None:
        activated = self._activate("creator")
        self.service.start_cloud_session(
            token=activated["token"],
            device_id="device-a",
            session_id="stale",
        )
        self._age_session("stale", 30)
        self.service.heartbeat_cloud_session(
            token=activated["token"], device_id="device-a", session_id="stale"
        )
        # No heartbeat for far longer than the stale window: the next request
        # commits the reservation plus the capped tail gap (H1) and closes
        # the row exactly once.
        self._age_session("stale", 600)
        state = self.service.validate_gateway_entitlement(
            token=activated["token"], device_id="device-a"
        )
        expected = 30 + min(
            600, self.service.settings.max_usage_delta_seconds
        )
        self.assertEqual(state["usedSeconds"], expected)
        self.assertEqual(state["reservedSeconds"], 0)
        self.assertEqual(
            state["remainingSeconds"], 60 * 60 - expected
        )

        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT status, reserved_seconds FROM cloud_sessions "
                "WHERE id = 'stale'"
            ).fetchone()
        self.assertEqual(row["status"], "closed")
        self.assertEqual(row["reserved_seconds"], 0)

    def test_gateway_validation_rejects_revoked_and_expired_entitlements(self) -> None:
        activated = self._activate("creator")
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE entitlements SET status = 'revoked' WHERE id = ?",
                (activated["entitlement"]["id"],),
            )
            connection.commit()
        with self.assertRaises(LicenseError) as revoked:
            self.service.validate_gateway_entitlement(
                token=activated["token"], device_id="device-a"
            )
        self.assertEqual(revoked.exception.code, "revoked")

        # Re-activate a fresh code and expire it after signing.
        expired = self._activate("creator", device_id="device-b")
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE entitlements SET expires_at = ? WHERE id = ?",
                (
                    iso(utcnow() - timedelta(seconds=1)),
                    expired["entitlement"]["id"],
                ),
            )
            connection.commit()
        with self.assertRaises(LicenseError) as raised:
            self.service.validate_gateway_entitlement(
                token=expired["token"], device_id="device-b"
            )
        self.assertIn(raised.exception.code, {"expired", "invalid_token"})

    def test_gateway_validation_rejects_a_different_device(self) -> None:
        activated = self._activate("creator")
        with self.assertRaises(LicenseError) as raised:
            self.service.validate_gateway_entitlement(
                token=activated["token"], device_id="device-b"
            )
        self.assertEqual(raised.exception.code, "device_mismatch")


if __name__ == "__main__":
    unittest.main()
