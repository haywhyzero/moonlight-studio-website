from __future__ import annotations

import hashlib
import hmac
import json
import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

try:
    from server.app import create_app
    from server.config import Settings
    from server.payments import PaymentVerification
except ModuleNotFoundError:
    from app import create_app
    from config import Settings
    from payments import PaymentVerification

CODE_RE = re.compile(r"ML-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}")


class AppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            database_path=Path(self.temp.name) / "web.sqlite3",
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="mock",
            public_base_url="http://testserver",
            gateway_secret="test-gateway-secret",
            buds_access_token="test-buds",
        )
        self.app = create_app(self.settings)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_public_pages_render(self) -> None:
        for path in ("/", "/pricing", "/requirements", "/activate", "/healthz"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
        self.assertIn("Moonlight Studio", self.client.get("/").text)
        self.assertIn("Starter", self.client.get("/pricing").text)
        self.assertIn(
            "System requirements", self.client.get("/requirements").text
        )

    def test_buds_monthly_pass_only_renders_on_buds_page(self) -> None:
        pricing = self.client.get("/pricing").text
        plans = self.client.get("/api/plans").json()["plans"]
        self.assertNotIn("Monthly Pass", pricing)
        self.assertNotIn("bud_month", {plan["id"] for plan in plans})
        self.assertNotIn("₦70,000", pricing)

        buds = self.client.get("/buds?token=test-buds")
        self.assertEqual(buds.status_code, 200, buds.text)
        self.assertIn("Monthly Pass", buds.text)
        self.assertIn("₦70,000", buds.text)
        self.assertIn("30 days", buds.text)
        self.assertIn("2 hours of studio time per week for 30 days", buds.text)
        self.assertIn("Spark Pass", buds.text)
        self.assertIn("₦10,000", buds.text)

    def test_mock_checkout_to_activation(self) -> None:
        response = self.client.post(
            "/checkout",
            data={
                "plan_id": "starter",
                "term": "monthly",
                "email": "buyer@example.com",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertTrue(location.startswith("/mock/pay?"))

        pay_page = self.client.get(location)
        self.assertEqual(pay_page.status_code, 200)
        reference = re.search(
            r'name="reference" value="([^"]+)"', pay_page.text
        ).group(1)
        claim = re.search(r'name="claim" value="([^"]+)"', pay_page.text).group(1)

        paid = self.client.post(
            "/mock/pay",
            data={"reference": reference, "claim": claim},
            follow_redirects=False,
        )
        self.assertEqual(paid.status_code, 303)

        success = self.client.get(paid.headers["location"])
        self.assertEqual(success.status_code, 200)
        match = CODE_RE.search(success.text)
        self.assertIsNotNone(match)
        code = match.group(0)

        activation = self.client.post(
            "/api/v1/activate",
            json={
                "code": code,
                "deviceId": "device-a",
                "deviceName": "Test PC",
            },
        )
        self.assertEqual(activation.status_code, 200)
        body = activation.json()
        self.assertEqual(body["entitlement"]["planId"], "starter")
        self.assertEqual(body["usage"]["remainingSeconds"], 7200)

        usage = self.client.post(
            "/api/v1/usage",
            json={
                "token": body["token"],
                "deviceId": "device-a",
                "eventId": "event-1",
                "seconds": 120,
            },
        )
        self.assertEqual(usage.status_code, 200)
        self.assertEqual(usage.json()["remainingSeconds"], 7080)

    def test_success_page_heals_a_missing_code_row(self) -> None:
        service = self.app.state.service
        order, claim = service.create_order(
            plan_id="starter",
            term="monthly",
            email="buyer@example.com",
            provider="mock",
        )
        service.mark_paid(
            PaymentVerification(
                success=True,
                reference=order["reference"],
                amount_kobo=0,
                currency=order["currency"],
                event_id="evt-heal",
                raw={},
            ),
            provider_name="mock",
        )
        with self.app.state.database.connect() as connection:
            connection.execute(
                "DELETE FROM subscription_codes WHERE order_id = ?", (order["id"],)
            )
            connection.commit()

        success = self.client.get(f"/checkout/success?claim={claim}")
        self.assertEqual(success.status_code, 200)
        code = service.code_for_order(service.get_order(order["reference"]))
        self.assertRegex(code, CODE_RE)

        activation = self.client.post(
            "/api/v1/activate",
            json={"code": code, "deviceId": "device-a", "deviceName": "Test PC"},
        )
        self.assertEqual(activation.status_code, 200, activation.text)

    def test_rejects_bad_email_and_unknown_plan(self) -> None:
        bad_email = self.client.post(
            "/checkout",
            data={"plan_id": "starter", "term": "monthly", "email": "nope"},
        )
        self.assertEqual(bad_email.status_code, 400)
        unknown = self.client.post(
            "/checkout",
            data={
                "plan_id": "enterprise",
                "term": "monthly",
                "email": "buyer@example.com",
            },
        )
        self.assertEqual(unknown.status_code, 400)

    def test_activation_rejects_unknown_code(self) -> None:
        response = self.client.post(
            "/api/v1/activate",
            json={"code": "ML-AAAA-BBBB-CCCC", "deviceId": "device-a"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "unknown_code")

    def test_paystack_webhook_fulfils_once(self) -> None:
        settings = Settings(
            database_path=Path(self.temp.name) / "paystack.sqlite3",
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="paystack",
            paystack_secret_key="sk_test_moonlight",
            public_base_url="http://testserver",
        )
        app = create_app(settings)
        client = TestClient(app)
        order, _ = app.state.service.create_order(
            plan_id="creator",
            term="six_months",
            email="buyer@example.com",
            provider="paystack",
        )
        payload = {
            "event": "charge.success",
            "data": {
                "id": 991,
                "reference": order["reference"],
                "status": "success",
                "amount": order["amount_kobo"],
                "currency": "NGN",
            },
        }
        body = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(
            b"sk_test_moonlight", body, hashlib.sha512
        ).hexdigest()
        headers = {
            "content-type": "application/json",
            "x-paystack-signature": signature,
        }
        first = client.post("/webhooks/paystack", content=body, headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        paid = app.state.service.get_order(order["reference"])
        self.assertEqual(paid["status"], "paid")

        second = client.post("/webhooks/paystack", content=body, headers=headers)
        self.assertEqual(second.status_code, 200, second.text)
        code = app.state.service.code_for_order(paid)
        self.assertRegex(code, CODE_RE)

    def test_paystack_webhook_rejects_bad_signature(self) -> None:
        settings = Settings(
            database_path=Path(self.temp.name) / "paystack-bad.sqlite3",
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="paystack",
            paystack_secret_key="sk_test_moonlight",
            public_base_url="http://testserver",
        )
        client = TestClient(create_app(settings))
        response = client.post(
            "/webhooks/paystack",
            content=b'{"event":"charge.success"}',
            headers={
                "content-type": "application/json",
                "x-paystack-signature": "bad",
            },
        )
        self.assertEqual(response.status_code, 502)

    def test_mock_pay_requires_a_matching_claim(self) -> None:
        order, claim = self.app.state.service.create_order(
            plan_id="starter",
            term="monthly",
            email="buyer@example.com",
            provider="mock",
        )
        good = self.client.get(
            f"/mock/pay?reference={order['reference']}&claim={claim}"
        )
        self.assertEqual(good.status_code, 200)

        wrong = self.client.get(
            f"/mock/pay?reference={order['reference']}&claim=not-the-claim"
        )
        self.assertEqual(wrong.status_code, 404)

        posted = self.client.post(
            "/mock/pay",
            data={"reference": order["reference"], "claim": "not-the-claim"},
            follow_redirects=False,
        )
        self.assertEqual(posted.status_code, 404)
        self.assertEqual(
            self.app.state.service.get_order(order["reference"])["status"],
            "pending",
        )

    def test_activation_rate_limit_returns_429(self) -> None:
        settings = Settings(
            database_path=Path(self.temp.name) / "limited.sqlite3",
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="mock",
            public_base_url="http://testserver",
            activation_attempts_per_hour=2,
        )
        client = TestClient(create_app(settings))
        payload = {"code": "ML-AAAA-BBBB-CCCC", "deviceId": "device-a"}
        self.assertEqual(client.post("/api/v1/activate", json=payload).status_code, 400)
        self.assertEqual(client.post("/api/v1/activate", json=payload).status_code, 400)
        blocked = client.post("/api/v1/activate", json=payload)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["code"], "rate_limited")

    def _activate_via_service(self, plan_id: str = "creator", device: str = "device-a"):
        service = self.app.state.service
        order, _ = service.create_order(
            plan_id=plan_id,
            term="monthly",
            email="buyer@example.com",
            provider="mock",
        )
        service.mark_paid(
            PaymentVerification(
                success=True,
                reference=order["reference"],
                amount_kobo=0,
                currency=order["currency"],
                event_id=f"evt-{plan_id}-{device}",
                raw={},
            ),
            provider_name="mock",
        )
        return service.activate(
            code=service.code_for_order(service.get_order(order["reference"])),
            device_id=device,
        )

    def test_gateway_endpoints_require_the_shared_secret(self) -> None:
        activated = self._activate_via_service()
        payload = {"token": activated["token"], "deviceId": "device-a"}
        missing = self.client.post("/api/v1/gateway/validate", json=payload)
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.json()["code"], "gateway_unauthorized")

        wrong = self.client.post(
            "/api/v1/gateway/validate",
            json=payload,
            headers={"x-gateway-secret": "wrong"},
        )
        self.assertEqual(wrong.status_code, 401)

        good = self.client.post(
            "/api/v1/gateway/validate",
            json=payload,
            headers={"x-gateway-secret": "test-gateway-secret"},
        )
        self.assertEqual(good.status_code, 200, good.text)
        self.assertEqual(good.json()["planId"], "creator")
        self.assertTrue(good.json()["cloudAllowed"])
        self.assertEqual(good.json()["limitSeconds"], 60 * 60)

    def test_gateway_endpoints_are_hidden_without_a_configured_secret(self) -> None:
        settings = Settings(
            database_path=Path(self.temp.name) / "no-gateway.sqlite3",
            license_secret="test-license-secret",
            code_pepper="test-code-pepper",
            payment_provider="mock",
            public_base_url="http://testserver",
        )
        client = TestClient(create_app(settings))
        response = client.post(
            "/api/v1/gateway/validate",
            json={"token": "x", "deviceId": "y"},
            headers={"x-gateway-secret": "anything"},
        )
        self.assertEqual(response.status_code, 404)

    def test_gateway_rejects_missing_invalid_and_mismatched_entitlements(self) -> None:
        headers = {"x-gateway-secret": "test-gateway-secret"}
        invalid = self.client.post(
            "/api/v1/gateway/validate",
            json={"token": "not-a-token", "deviceId": "device-a"},
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(invalid.json()["code"], "invalid_token")

        activated = self._activate_via_service()
        mismatched = self.client.post(
            "/api/v1/gateway/validate",
            json={"token": activated["token"], "deviceId": "device-b"},
            headers=headers,
        )
        self.assertEqual(mismatched.status_code, 403)
        self.assertEqual(mismatched.json()["code"], "device_mismatch")

    def test_gateway_session_lifecycle_over_http(self) -> None:
        headers = {"x-gateway-secret": "test-gateway-secret"}
        activated = self._activate_via_service()
        payload = {
            "token": activated["token"],
            "deviceId": "device-a",
            "sessionId": "http-session",
        }
        start = self.client.post(
            "/api/v1/gateway/session/start", json=payload, headers=headers
        )
        self.assertEqual(start.status_code, 200, start.text)
        self.assertTrue(start.json()["active"])

        heartbeat = self.client.post(
            "/api/v1/gateway/session/heartbeat", json=payload, headers=headers
        )
        self.assertEqual(heartbeat.status_code, 200, heartbeat.text)
        self.assertFalse(heartbeat.json()["exhausted"])

        end = self.client.post(
            "/api/v1/gateway/session/end", json=payload, headers=headers
        )
        self.assertEqual(end.status_code, 200, end.text)
        self.assertFalse(end.json()["active"])

        # A retried end request remains idempotent.
        again = self.client.post(
            "/api/v1/gateway/session/end", json=payload, headers=headers
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["usedSeconds"], 0)

    def test_gateway_allows_starter_daily_cloud_access(self) -> None:
        headers = {"x-gateway-secret": "test-gateway-secret"}
        activated = self._activate_via_service(plan_id="starter")
        response = self.client.post(
            "/api/v1/gateway/session/start",
            json={
                "token": activated["token"],
                "deviceId": "device-a",
                "sessionId": "starter-session",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["limitSeconds"], 30 * 60)

    def test_production_refuses_mock_payments(self) -> None:
        settings = Settings(
            database_path=Path(self.temp.name) / "prod.sqlite3",
            license_secret="a-real-production-secret",
            code_pepper="a-real-pepper",
            payment_provider="mock",
            public_base_url="https://studio.example.com",
        )
        with self.assertRaises(RuntimeError):
            create_app(settings)

    def test_production_refuses_default_secret(self) -> None:
        settings = Settings(
            database_path=Path(self.temp.name) / "prod-secret.sqlite3",
            payment_provider="paystack",
            paystack_secret_key="sk_test",
            public_base_url="https://studio.example.com",
        )
        with self.assertRaises(RuntimeError):
            create_app(settings)


if __name__ == "__main__":
    unittest.main()
