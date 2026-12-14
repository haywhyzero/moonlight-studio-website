"""Business logic for checkout fulfilment, activation, and usage quotas."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

try:
    from .config import Settings
    from .db import Database
    from .payments import PaymentError, PaymentVerification, build_payment_provider
    from .plans import PLAN_TERMS, TERMS, Plan, add_months, get_plan
    from .security import (
        claim_hash,
        code_hash,
        constant_time_equals,
        derive_code,
        format_code,
        iso,
        new_claim_token,
        normalize_code,
        parse_iso,
        sign_entitlement,
        utcnow,
        verify_entitlement,
    )
    from .email_service import send_receipt_email
except (ImportError, ValueError):
    from config import Settings
    from db import Database
    from payments import PaymentError, PaymentVerification, build_payment_provider
    from plans import PLAN_TERMS, TERMS, Plan, add_months, get_plan
    from security import (
        claim_hash,
        code_hash,
        constant_time_equals,
        derive_code,
        format_code,
        iso,
        new_claim_token,
        normalize_code,
        parse_iso,
        sign_entitlement,
        utcnow,
        verify_entitlement,
    )
    from email_service import send_receipt_email

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class LicenseError(Exception):
    def __init__(self, message: str, *, status_code: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class LicenseService:
    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings

    def check_rate_limit(
        self,
        *,
        scope: str,
        key: str,
        limit: int,
        window_seconds: int = 3600,
    ) -> None:
        """Persist a timestamped attempt and reject over-budget callers.

        The budget lives in SQLite rather than process memory so restarting the
        service, or running several workers, cannot reset an attacker's window.
        A non-positive limit disables the check.
        """
        if limit <= 0:
            return
        now = time.time()
        cutoff = now - window_seconds
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM rate_limit_events WHERE at < ?", (cutoff,)
            )
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM rate_limit_events "
                "WHERE scope = ? AND key = ?",
                (scope, key),
            ).fetchone()
            if int(row["count"]) >= limit:
                connection.rollback()
                raise LicenseError(
                    "Too many attempts. Try again later.",
                    status_code=429,
                    code="rate_limited",
                )
            connection.execute(
                "INSERT INTO rate_limit_events (scope, key, at) VALUES (?, ?, ?)",
                (scope, key, now),
            )
            connection.commit()

    # ------------------------------------------------------------------ plans
    def plan_payloads(self, include_single_use: bool = False) -> list[dict[str, Any]]:
        plans = []
        for plan in sorted(
            _plans(), key=lambda item: item.monthly_price_kobo
        ):
            if plan.is_single_use and not include_single_use:
                continue
            plans.append(
                {
                    "id": plan.id,
                    "name": plan.name,
                    "tagline": plan.tagline,
                    "monthlyPriceKobo": plan.monthly_price_kobo,
                    "dailyHours": plan.daily_hours,
                    "maxDevices": plan.max_devices,
                    "maxWidth": plan.max_width,
                    "maxHeight": plan.max_height,
                    "maxFps": plan.max_fps,
                    "cloudMinutes": plan.cloud_minutes,
                    "features": list(plan.features),
                    "recommended": plan.recommended,
                    "isSingleUse": plan.is_single_use,
                    "isLifetime": plan.is_lifetime,
                    "durationDays": plan.duration_days,
        "weeklyHours": plan.weekly_hours,
                    "terms": {
                        term: {
                            "label": spec["label"],
                            "months": spec["months"],
                            "discountPercent": spec["discount_percent"],
                            "priceKobo": plan.price_for(term),
                        }
                        for term, spec in TERMS.items()
                    },
                }
            )
        return plans


    # ----------------------------------------------------------------- orders
    def create_order(
        self, *, plan_id: str, term: str, email: str, provider: str
    ) -> tuple[dict[str, Any], str]:
        plan = get_plan(plan_id)
        if plan is None:
            raise LicenseError("Choose a valid plan.", code="unknown_plan")
        if term not in PLAN_TERMS:
            raise LicenseError("Choose a valid billing term.", code="unknown_term")
        email = email.strip()
        if len(email) > 254 or not EMAIL_RE.match(email):
            raise LicenseError("Enter a valid email address.", code="invalid_email")

        reference = f"ml_{uuid.uuid4().hex}"
        claim = new_claim_token()
        order = {
            "id": uuid.uuid4().hex,
            "reference": reference,
            "provider": provider,
            "email": email,
            "plan_id": plan.id,
            "term": term,
            "amount_kobo": plan.price_for(term),
            "currency": self._currency(provider),
            "status": "pending",
            "claim_hash": claim_hash(claim, self.settings.resolved_code_pepper),
            "created_at": iso(utcnow()),
            "paid_at": None,
        }
        with self.db.connect() as connection:
            connection.execute(
                """
                INSERT INTO orders (
                    id, reference, provider, email, plan_id, term, amount_kobo,
                    currency, status, claim_hash, created_at, paid_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order["id"],
                    order["reference"],
                    order["provider"],
                    order["email"],
                    order["plan_id"],
                    order["term"],
                    order["amount_kobo"],
                    order["currency"],
                    order["status"],
                    order["claim_hash"],
                    order["created_at"],
                    order["paid_at"],
                ),
            )
            connection.commit()
        return order, claim

    def get_order(self, reference: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM orders WHERE reference = ?", (reference,)
            ).fetchone()
        return _row(row) if row else None

    def get_order_by_claim(self, claim: str) -> dict[str, Any] | None:
        hashed = claim_hash(claim, self.settings.resolved_code_pepper)
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM orders WHERE claim_hash = ?", (hashed,)
            ).fetchone()
        order = _row(row) if row else None
        if order is None:
            return None
        # M10: a claim URL is a bearer secret that lands in proxy logs and
        # browser history, so unpaid claims expire: orders older than 7
        # days stop resolving claims.
        try:
            age = (utcnow() - parse_iso(order["created_at"])).total_seconds()
        except ValueError:
            age = 0
        if age > 7 * 24 * 3600 and order["status"] != "paid":
            return None
        return order

    def purge_stale_pending_orders(
        self, *, retention_days: int | None = None, now: datetime | None = None
    ) -> int:
        """Delete unpaid orders abandoned past the retention window.

        A cancelled hosted checkout never reaches verify_and_fulfill, so
        the 'pending' row would otherwise live forever. Pending rows have
        no child rows (codes/entitlements are only created by _ensure_code
        on payment), so deletion cannot orphan a code. Rows must survive
        long enough for the provider callback/webhook and the 7-day claim
        expiry in get_order_by_claim; retention defaults to 14 days (2x).
        'paid' rows are never touched. Non-positive retention disables
        the purge. Runs at startup (see app.py); safe to call anytime.
        """
        days = (
            self.settings.pending_order_retention_days
            if retention_days is None
            else retention_days
        )
        if days <= 0:
            return 0
        cutoff = iso((now or utcnow()) - timedelta(days=days))
        with self.db.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM orders WHERE status = 'pending' AND created_at < ?",
                (cutoff,),
            )
            connection.commit()
            deleted = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        return int(deleted)

    def checkout_url(self, order: dict[str, Any], claim: str) -> str:
        try:
            provider = build_payment_provider(self.settings)
        except PaymentError as exc:
            raise LicenseError(str(exc), status_code=503, code="payment_unavailable")
        callback = (
            f"{self.settings.callback_base}/payment/callback?"
            f"provider={provider.name}&claim={claim}"
        )
        try:
            return provider.initialize(
                reference=order["reference"],
                email=order["email"],
                amount_kobo=order["amount_kobo"],
                currency=order["currency"],
                callback_url=callback,
            )
        except PaymentError as exc:
            raise LicenseError(str(exc), status_code=502, code="payment_error")

    def verify_and_fulfill(
        self, *, reference: str, provider_name: str
    ) -> dict[str, Any]:
        order = self.get_order(reference)
        if order is None:
            raise LicenseError("Order not found.", status_code=404, code="order_not_found")
        if order["status"] == "paid":
            # A paid order can exist without its code row if an earlier
            # fulfilment died between marking it paid and persisting the code.
            self._ensure_code(order)
            return order
        if order["provider"] != provider_name:
            raise LicenseError("Payment provider mismatch.", code="provider_mismatch")
        try:
            provider = build_payment_provider(self.settings)
            verification = provider.verify(reference)
        except PaymentError as exc:
            raise LicenseError(str(exc), status_code=502, code="payment_error")
        return self.mark_paid(verification, provider_name=provider_name)

    def mark_paid(
        self, verification: PaymentVerification, *, provider_name: str
    ) -> dict[str, Any]:
        if not verification.success:
            raise LicenseError(
                "Payment was not successful.", status_code=402, code="payment_failed"
            )
        order = self.get_order(verification.reference)
        if order is None:
            raise LicenseError("Order not found.", status_code=404, code="order_not_found")
        if order["provider"] != provider_name:
            raise LicenseError("Payment provider mismatch.", code="provider_mismatch")
        if order["status"] == "paid":
            self._ensure_code(order)
            return order
        # M5: a zero/missing amount previously skipped the check
        # entirely. A non-mock provider must report a real amount, and
        # any reported amount must still cover the plan price (the mock
        # adapter reports 0, which is only accepted because it cannot
        # reach this path with a forged provider mismatch).
        if provider_name != "mock" and not verification.amount_kobo:
            raise LicenseError(
                "The paid amount is missing.",
                status_code=402,
                code="amount_mismatch",
            )
        if verification.amount_kobo and (
            verification.amount_kobo < order["amount_kobo"]
        ):
            raise LicenseError(
                "The paid amount is less than the plan price.",
                status_code=402,
                code="amount_mismatch",
            )
            raise LicenseError(
                "The paid amount is less than the plan price.",
                status_code=402,
                code="amount_mismatch",
            )
        if verification.currency and not constant_time_equals(
            str(verification.currency).upper(), str(order["currency"]).upper()
        ):
            raise LicenseError(
                "The payment currency does not match the order.",
                status_code=402,
                code="currency_mismatch",
            )
        if provider_name != "mock" and not verification.currency:
            # M5: a real provider must confirm which currency it charged.
            raise LicenseError(
                "The payment currency is missing.",
                status_code=402,
                code="currency_mismatch",
            )
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE orders SET status = 'paid', paid_at = ? WHERE id = ?",
                (iso(utcnow()), order["id"]),
            )
            connection.commit()
        order["status"] = "paid"
        self._ensure_code(order)
        self.send_receipt_if_needed(order)
        return order

    def send_receipt_if_needed(self, order: dict[str, Any]) -> bool:
        """Send receipt email to buyer via Resend once paid, idempotently."""
        if self.settings.is_mock_payments:
            return False
        if not self.settings.resend_api_key:
            return False
        if order.get("status") != "paid":
            return False

        with self.db.connect() as connection:
            cur = connection.execute(
                "UPDATE orders SET receipt_sent_at = ? WHERE id = ? AND receipt_sent_at IS NULL",
                (iso(utcnow()), order["id"]),
            )
            connection.commit()
            should_send = cur.rowcount > 0

        if not should_send:
            return False

        code = self.code_for_order(order)
        plan = get_plan(order["plan_id"])
        return send_receipt_email(
            order=order,
            plan=plan,
            code=code,
            settings=self.settings,
        )

    def record_webhook(
        self, *, event_id: str, provider: str, payload: bytes
    ) -> bool:
        """Record a webhook idempotently. Returns False for a duplicate."""
        digest = hashlib.sha256(payload).hexdigest()
        with self.db.connect() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO webhook_events (event_id, provider, received_at, payload_hash)
                    VALUES (?, ?, ?, ?)
                    """,
                    (event_id, provider, iso(utcnow()), digest),
                )
                connection.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    # ------------------------------------------------------------------ codes
    def code_for_order(self, order: dict[str, Any]) -> str:
        return derive_code(order["id"], self.settings.resolved_code_pepper)

    def ensure_code_for_order(self, order: dict[str, Any]) -> dict[str, Any]:
        """Persist the order's code row if it is missing, then return it."""
        return self._ensure_code(order)

    def _ensure_code(self, order: dict[str, Any]) -> dict[str, Any]:
        code = self.code_for_order(order)
        hashed = code_hash(code, self.settings.resolved_code_pepper)
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM subscription_codes WHERE order_id = ?", (order["id"],)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO subscription_codes (
                        id, order_id, code_hash, plan_id, term, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'unused', ?)
                    """,
                    (
                        uuid.uuid4().hex,
                        order["id"],
                        hashed,
                        order["plan_id"],
                        order["term"],
                        iso(utcnow()),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM subscription_codes WHERE order_id = ?",
                    (order["id"],),
                ).fetchone()
        return _row(row) if row else {}

    # ------------------------------------------------------------- activation
    @staticmethod
    def _expiry_for(plan: Plan, starts: datetime, term: str) -> datetime:
        if plan.duration_days:
            return starts + timedelta(days=plan.duration_days)
        return add_months(starts, plan.months_for(term))

    def activate(
        self, *, code: str, device_id: str, device_name: str = ""
    ) -> dict[str, Any]:
        try:
            normalized = normalize_code(code)
        except ValueError as exc:
            raise LicenseError(str(exc), code="invalid_code") from exc
        device_id = device_id.strip()
        if not device_id:
            raise LicenseError("A device id is required.", code="missing_device")
        hashed = code_hash(normalized, self.settings.resolved_code_pepper)

        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT c.*, o.status AS order_status
                    FROM subscription_codes c
                    JOIN orders o ON o.id = c.order_id
                    WHERE c.code_hash = ?
                    """,
                    (hashed,),
                ).fetchone()
                if row is None:
                    raise LicenseError(
                        "That code was not found. Check it and try again.",
                        code="unknown_code",
                    )
                code_row = _row(row)
                if code_row["order_status"] != "paid":
                    raise LicenseError(
                        "This code is not active yet. Contact support if payment succeeded.",
                        code="unpaid_code",
                    )
                if code_row["status"] == "revoked":
                    raise LicenseError(
                        "This code has been revoked.", code="revoked_code"
                    )
                plan = get_plan(code_row["plan_id"])
                if plan is None:
                    raise LicenseError(
                        "The plan for this code is no longer available.",
                        code="unknown_plan",
                    )

                # Re-entering the code on an already-activated device is a
                # harmless retry and returns that device's entitlement.
                existing = connection.execute(
                    "SELECT * FROM entitlements WHERE code_id = ? AND device_id = ?",
                    (code_row["id"], device_id),
                ).fetchone()
                if existing is not None:
                    entitlement = _row(existing)
                    if entitlement["status"] == "removed":
                        # "Remove this device" frees the slot but keeps the
                        # row, so the same machine can rejoin while a slot is
                        # free. A support revocation stays final.
                        now = utcnow()
                        if parse_iso(entitlement["expires_at"]) <= now:
                            raise LicenseError(
                                "This subscription has expired. Buy a new plan "
                                "and activate the new code.",
                                status_code=402,
                                code="code_expired",
                            )
                        active_count = connection.execute(
                            """
                            SELECT COUNT(*) AS count FROM entitlements
                            WHERE code_id = ? AND status = 'active'
                            """,
                            (code_row["id"],),
                        ).fetchone()
                        used = int(active_count["count"]) if active_count else 0
                        if used >= plan.max_devices:
                            raise LicenseError(
                                f"This subscription is already active on "
                                f"{used} of {plan.max_devices} allowed "
                                "device(s). Remove a device first, or contact "
                                "support to move it.",
                                status_code=409,
                                code="device_limit",
                            )
                        name = device_name.strip()[:120] or entitlement["device_name"]
                        connection.execute(
                            "UPDATE entitlements SET status = 'active', "
                            "device_name = ? WHERE id = ?",
                            (name, entitlement["id"]),
                        )
                        entitlement["status"] = "active"
                        entitlement["device_name"] = name
                        connection.commit()
                        return self._activation_response(entitlement)
                    if entitlement["status"] != "active":
                        raise LicenseError(
                            "This device was removed from the subscription by "
                            "support. Contact support to add it again.",
                            status_code=403,
                            code="revoked",
                        )
                    connection.commit()
                    return self._activation_response(entitlement)

                if code_row["status"] not in {"unused", "redeemed"}:
                    raise LicenseError(
                        "This code cannot be redeemed.", code="code_unusable"
                    )

                # Every device on one code shares the first activation's term,
                # even if it is added weeks later.
                first = connection.execute(
                    """
                    SELECT starts_at, expires_at FROM entitlements
                    WHERE code_id = ? ORDER BY created_at ASC LIMIT 1
                    """,
                    (code_row["id"],),
                ).fetchone()
                now = utcnow()
                if first is not None:
                    starts = parse_iso(first["starts_at"])
                    expires = parse_iso(first["expires_at"])
                elif code_row["redeemed_at"]:
                    starts = parse_iso(code_row["redeemed_at"])
                    expires = self._expiry_for(
                        plan, starts, code_row["term"]
                    )
                else:
                    starts = now
                    expires = self._expiry_for(
                        plan, starts, code_row["term"]
                    )
                if expires <= now:
                    raise LicenseError(
                        "This subscription has expired. Buy a new plan and "
                        "activate the new code.",
                        status_code=402,
                        code="code_expired",
                    )

                active_count = connection.execute(
                    """
                    SELECT COUNT(*) AS count FROM entitlements
                    WHERE code_id = ? AND status = 'active'
                    """,
                    (code_row["id"],),
                ).fetchone()
                used = int(active_count["count"]) if active_count else 0
                if used >= plan.max_devices:
                    raise LicenseError(
                        f"This subscription is already active on {used} of "
                        f"{plan.max_devices} allowed device(s). Remove a device "
                        "first, or contact support to move it.",
                        status_code=409,
                        code="device_limit",
                    )

                entitlement = {
                    "id": uuid.uuid4().hex,
                    "code_id": code_row["id"],
                    "order_id": code_row["order_id"],
                    "plan_id": plan.id,
                    "term": code_row["term"],
                    "device_id": device_id,
                    "device_name": device_name.strip()[:120],
                    "starts_at": iso(starts),
                    "expires_at": iso(expires),
                    "status": "active",
                    "created_at": iso(now),
                }
                connection.execute(
                    """
                    INSERT INTO entitlements (
                        id, code_id, order_id, plan_id, term, device_id,
                        device_name, starts_at, expires_at, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entitlement["id"],
                        entitlement["code_id"],
                        entitlement["order_id"],
                        entitlement["plan_id"],
                        entitlement["term"],
                        entitlement["device_id"],
                        entitlement["device_name"],
                        entitlement["starts_at"],
                        entitlement["expires_at"],
                        entitlement["status"],
                        entitlement["created_at"],
                    ),
                )
                if code_row["status"] == "unused":
                    connection.execute(
                        "UPDATE subscription_codes SET status = 'redeemed', "
                        "redeemed_at = ?, redeemed_device = ? WHERE id = ?",
                        (iso(now), device_id, code_row["id"]),
                    )
                connection.commit()
                return self._activation_response(entitlement)
            except LicenseError:
                connection.rollback()
                raise
            except Exception:
                connection.rollback()
                raise

    def refresh(self, *, token: str, device_id: str) -> dict[str, Any]:
        payload = self._verify_token(token, device_id)
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM entitlements WHERE id = ?", (payload["sub"],)
            ).fetchone()
        if row is None:
            raise LicenseError(
                "This subscription no longer exists.", status_code=404, code="not_found"
            )
        entitlement = _row(row)
        if entitlement["status"] != "active":
            raise LicenseError(
                "This subscription has been revoked.", status_code=403, code="revoked"
            )
        return self._activation_response(entitlement)

    def deactivate(self, *, token: str, device_id: str) -> dict[str, Any]:
        """Remove this device from the subscription and free its slot.

        The row is kept with status `removed` so the same machine can activate
        the same code again while a slot is free. Support revocations use
        `revoked` and cannot be undone by the client.
        """
        payload = self._verify_token(token, device_id)
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM entitlements WHERE id = ? AND device_id = ?",
                (payload["sub"], device_id),
            ).fetchone()
            if row is None:
                raise LicenseError(
                    "This device's activation was not found.",
                    status_code=404,
                    code="not_found",
                )
            entitlement = _row(row)
            if entitlement["status"] == "revoked":
                # A support revocation is final. Without this guard the client
                # could call deactivate and turn `revoked` into `removed`,
                # then rejoin the code with the same signed token.
                raise LicenseError(
                    "This subscription was revoked by support.",
                    status_code=403,
                    code="revoked",
                )
            if entitlement["status"] == "removed":
                return {"ok": True, "status": "removed"}
            connection.execute(
                "UPDATE entitlements SET status = 'removed' "
                "WHERE id = ? AND status = 'active'",
                (payload["sub"],),
            )
            connection.commit()
        return {"ok": True, "status": "removed"}


    # ------------------------------------------------------------------ usage
    def record_usage(
        self,
        *,
        token: str,
        device_id: str,
        event_id: str,
        seconds: int,
    ) -> dict[str, Any]:
        payload = self._verify_token(token, device_id)
        seconds = max(0, min(int(seconds), self.settings.max_usage_delta_seconds))
        # H2: reject over-length ids instead of silently truncating
        # them: truncated ids collide, and one collision suppresses
        # charging for every later event sharing the prefix.
        event_id = event_id.strip()
        if not event_id:
            raise LicenseError("A usage event id is required.", code="missing_event")
        if len(event_id) > 96:
            raise LicenseError("Usage event id is too long.", code="invalid_event")
        now = utcnow()
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM entitlements WHERE id = ?", (payload["sub"],)
            ).fetchone()
            if row is None:
                raise LicenseError(
                    "This subscription no longer exists.",
                    status_code=404,
                    code="not_found",
                )
            entitlement = _row(row)
            if entitlement["status"] != "active":
                raise LicenseError(
                    "This subscription has been revoked.",
                    status_code=403,
                    code="revoked",
                )
            if parse_iso(entitlement["expires_at"]) <= now:
                raise LicenseError(
                    "This subscription has expired.",
                    status_code=402,
                    code="expired",
                )

            # The client reports its own elapsed time, but a modified client
            # could report zero forever. The server also measures the gap
            # between this device's heartbeats and charges the larger value,
            # capped like a normal delta. Long gaps (sleep, offline) fall back
            # to the reported value so a resumed app is not billed for hours.
            elapsed = 0
            if entitlement.get("last_usage_at"):
                try:
                    elapsed = int(
                        (now - parse_iso(entitlement["last_usage_at"]))
                        .total_seconds()
                    )
                except ValueError:
                    elapsed = 0
                if (
                    elapsed < 0
                    or elapsed > self.settings.max_usage_delta_seconds * 2
                ):
                    elapsed = 0
            charge = min(
                max(seconds, elapsed), self.settings.max_usage_delta_seconds
            )

            day = now.date().isoformat()
            plan = get_plan(entitlement["plan_id"])
            if plan is None:
                raise LicenseError("Unknown plan.", code="unknown_plan")
            # H2: dedupe on (entitlement_id, event_id) and keep billing
            # the server-measured gap for replays. Only the client-reported
            # seconds are deduped; a repeated eventId used to skip the
            # charge while still refreshing last_usage_at, discarding the
            # server-measured gap too.
            existing = connection.execute(
                "SELECT 1 FROM usage_events WHERE entitlement_id = ? "
                "AND event_id = ?",
                (entitlement["id"], event_id),
            ).fetchone()
            if existing is not None:
                charge = min(
                    max(0, elapsed), self.settings.max_usage_delta_seconds
                )
            if charge > 0:
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO usage_events (
                            event_id, entitlement_id, code_id, day, seconds, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            entitlement["id"],
                            entitlement["code_id"],
                            day,
                            charge,
                            iso(now),
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO usage_daily (code_id, day, seconds, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(code_id, day) DO UPDATE SET
                            seconds = seconds + excluded.seconds,
                            updated_at = excluded.updated_at
                        """,
                        (entitlement["code_id"], day, charge, iso(now)),
                    )
            connection.execute(
                "UPDATE entitlements SET last_usage_at = ? WHERE id = ?",
                (iso(now), entitlement["id"]),
            )
            connection.commit()
            return self._usage_payload(connection, entitlement, plan, day)

    def usage_for(self, entitlement: dict[str, Any]) -> dict[str, Any]:
        plan = get_plan(entitlement["plan_id"])
        if plan is None:
            raise LicenseError("Unknown plan.", code="unknown_plan")
        with self.db.connect() as connection:
            return self._usage_payload(
                connection,
                entitlement,
                plan,
                utcnow().date().isoformat(),
            )

    # -------------------------------------------------------- cloud minutes
    #
    # Cloud GPU minutes are billed as wall-clock time of an authenticated
    # JoyAI WebSocket: the unit is one second of open cloud session, matching
    # the plan's "cloud GPU minutes" wording. Subscriptions and the monthly
    # Buds pass reset the counter per UTC calendar day; lifetime hour passes
    # get one pool that never resets.
    #
    # Accounting is reservation based. `cloud_usage` holds committed seconds;
    # `cloud_sessions` holds seconds reserved by live sockets. A session that
    # stops heartbeating is reaped and its reservation committed once, so a
    # crashed gateway cannot hold allowance forever or double-charge a retry.

    @staticmethod
    def _week_start(now: datetime) -> str:
        return (now - timedelta(days=now.weekday())).date().isoformat()

    @staticmethod
    def _cloud_period(plan: Plan, now: datetime) -> str:
        if plan.is_lifetime:
            return "lifetime"
        if plan.weekly_hours:
            # Weekly pass: one pool per ISO week, refilled each Monday.
            return LicenseService._week_start(now)
        return now.date().isoformat()

    @staticmethod
    def _cloud_limit_seconds(plan: Plan) -> int:
        return max(0, int(plan.cloud_minutes)) * 60

    def _commit_cloud_seconds(
        self,
        connection: sqlite3.Connection,
        code_id: str,
        period: str,
        seconds: int,
        now: datetime,
    ) -> None:
        if seconds <= 0:
            return
        connection.execute(
            """
            INSERT INTO cloud_usage (code_id, period, seconds, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(code_id, period) DO UPDATE SET
                seconds = seconds + excluded.seconds,
                updated_at = excluded.updated_at
            """,
            (code_id, period, seconds, iso(now)),
        )

    def _reap_stale_cloud_sessions(
        self,
        connection: sqlite3.Connection,
        code_id: str,
        now: datetime,
        *,
        exclude_session_id: str | None = None,
    ) -> None:
        cutoff = now - timedelta(
            seconds=max(1, self.settings.cloud_session_stale_seconds)
        )
        rows = connection.execute(
            """
            SELECT * FROM cloud_sessions
            WHERE code_id = ? AND status = 'active'
            """,
            (code_id,),
        ).fetchall()
        for row in rows:
            if exclude_session_id and row["id"] == exclude_session_id:
                # The caller is heartbeating this session right now; keep it
                # open so the reservation is charged to the live row.
                continue
            try:
                last_seen = parse_iso(row["last_seen_at"])
            except ValueError:
                last_seen = now
            if last_seen >= cutoff:
                continue
            # H1: an abandoned session also pays the gap between its
            # last heartbeat and the reap, capped like the delta.
            tail = int(max(0, (now - last_seen).total_seconds()))
            tail = min(tail, self.settings.max_usage_delta_seconds)
            charge = max(0, int(row["reserved_seconds"])) + tail
            if charge:
                # Commit to the day the session opened; an abandoned
                # session from a previous day must not consume today's
                # allowance.
                self._commit_cloud_seconds(
                    connection, code_id, row["period"], charge, now
                )
            connection.execute(
                """
                UPDATE cloud_sessions
                SET status = 'closed', reserved_seconds = 0, ended_at = ?
                WHERE id = ?
                """,
                (iso(now), row["id"]),
            )

    def _cloud_state(
        self,
        connection: sqlite3.Connection,
        entitlement: dict[str, Any],
        plan: Plan,
    ) -> dict[str, Any]:
        now = utcnow()
        period = self._cloud_period(plan, now)
        self._reap_stale_cloud_sessions(
            connection, entitlement["code_id"], now
        )
        committed_row = connection.execute(
            """
            SELECT COALESCE(SUM(seconds), 0) AS total FROM cloud_usage
            WHERE code_id = ? AND period = ?
            """,
            (entitlement["code_id"], period),
        ).fetchone()
        used = int(committed_row["total"]) if committed_row else 0
        reserved_row = connection.execute(
            """
            SELECT COALESCE(SUM(reserved_seconds), 0) AS total
            FROM cloud_sessions
            WHERE code_id = ? AND period = ? AND status = 'active'
            """,
            (entitlement["code_id"], period),
        ).fetchone()
        reserved = int(reserved_row["total"]) if reserved_row else 0
        limit = self._cloud_limit_seconds(plan)
        return {
            "period": period,
            "limitSeconds": limit,
            "usedSeconds": used,
            "reservedSeconds": reserved,
            "remainingSeconds": max(0, limit - used - reserved),
        }

    def _gateway_entitlement(
        self, token: str, device_id: str
    ) -> tuple[dict[str, Any], dict[str, Any], Plan]:
        payload = self._verify_token(token, device_id)
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM entitlements WHERE id = ?", (payload["sub"],)
            ).fetchone()
        if row is None:
            raise LicenseError(
                "This subscription no longer exists.",
                status_code=404,
                code="not_found",
            )
        entitlement = _row(row)
        if entitlement["status"] != "active":
            raise LicenseError(
                "This subscription has been revoked.",
                status_code=403,
                code="revoked",
            )
        if parse_iso(entitlement["expires_at"]) <= utcnow():
            raise LicenseError(
                "This subscription has expired.",
                status_code=402,
                code="expired",
            )
        plan = get_plan(entitlement["plan_id"])
        if plan is None:
            raise LicenseError("Unknown plan.", code="unknown_plan")
        return payload, entitlement, plan

    def validate_gateway_entitlement(
        self, *, token: str, device_id: str
    ) -> dict[str, Any]:
        """Authoritative check used by the JoyAI gateway.

        Verifies the signed device token and the current database state, so a
        revoked, removed, or expired entitlement is rejected even while its
        signature is still valid.
        """
        _, entitlement, plan = self._gateway_entitlement(token, device_id)
        with self.db.connect() as connection:
            state = self._cloud_state(connection, entitlement, plan)
            connection.commit()
        return {
            "ok": True,
            "entitlementId": entitlement["id"],
            "codeId": entitlement["code_id"],
            "deviceId": entitlement["device_id"],
            "planId": plan.id,
            "planName": plan.name,
            "term": entitlement["term"],
            "status": "active",
            "expiresAt": entitlement["expires_at"],
            "cloudAllowed": plan.cloud_minutes > 0,
            "cloudMinutes": plan.cloud_minutes,
            **state,
        }

    def start_cloud_session(
        self, *, token: str, device_id: str, session_id: str
    ) -> dict[str, Any]:
        session_id = session_id.strip()
        if not session_id or len(session_id) > 128:
            raise LicenseError(
                "A cloud session id is required.", code="missing_session"
            )
        _, entitlement, plan = self._gateway_entitlement(token, device_id)
        limit = self._cloud_limit_seconds(plan)
        if limit <= 0:
            raise LicenseError(
                "This plan does not include cloud GPU minutes.",
                status_code=403,
                code="cloud_not_included",
            )
        now = utcnow()
        period = self._cloud_period(plan, now)
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM entitlements WHERE id = ?",
                    (entitlement["id"],),
                ).fetchone()
                if (
                    row is None
                    or row["status"] != "active"
                    or parse_iso(row["expires_at"]) <= now
                ):
                    raise LicenseError(
                        "This subscription is no longer active.",
                        status_code=403,
                        code="revoked",
                    )
                existing = connection.execute(
                    "SELECT * FROM cloud_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["code_id"] != entitlement["code_id"]
                        or existing["device_id"] != device_id
                    ):
                        raise LicenseError(
                            "This session id belongs to another device.",
                            status_code=409,
                            code="session_conflict",
                        )
                    if existing["status"] == "active":
                        if existing["period"] != period:
                            reserved = max(
                                0, int(existing["reserved_seconds"])
                            )
                            if reserved:
                                self._commit_cloud_seconds(
                                    connection,
                                    entitlement["code_id"],
                                    existing["period"],
                                    reserved,
                                    now,
                                )
                            connection.execute(
                                """
                                UPDATE cloud_sessions
                                SET period = ?, reserved_seconds = 0,
                                    last_seen_at = ?
                                WHERE id = ?
                                """,
                                (period, iso(now), session_id),
                            )
                        state = self._cloud_state(
                            connection, entitlement, plan
                        )
                        connection.commit()
                        return {
                            **state,
                            "sessionId": session_id,
                            "active": True,
                            "cloudAllowed": True,
                        }
                    raise LicenseError(
                        "This cloud session has already ended.",
                        status_code=409,
                        code="session_closed",
                    )

                state = self._cloud_state(connection, entitlement, plan)
                if state["remainingSeconds"] <= 0:
                    raise LicenseError(
                        "Cloud GPU minutes are exhausted for today. Wait for "
                        "the daily reset or buy a new plan.",
                        status_code=402,
                        code="cloud_exhausted",
                    )
                connection.execute(
                    """
                    INSERT INTO cloud_sessions (
                        id, code_id, entitlement_id, device_id, period,
                        reserved_seconds, started_at, last_seen_at, status
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, 'active')
                    """,
                    (
                        session_id,
                        entitlement["code_id"],
                        entitlement["id"],
                        device_id,
                        period,
                        iso(now),
                        iso(now),
                    ),
                )
                state = self._cloud_state(connection, entitlement, plan)
                connection.commit()
                return {
                    **state,
                    "sessionId": session_id,
                    "active": True,
                    "cloudAllowed": True,
                }
            except LicenseError:
                connection.rollback()
                raise
            except Exception:
                connection.rollback()
                raise

    def heartbeat_cloud_session(
        self, *, token: str, device_id: str, session_id: str
    ) -> dict[str, Any]:
        _, entitlement, plan = self._gateway_entitlement(token, device_id)
        now = utcnow()
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                session = connection.execute(
                    "SELECT * FROM cloud_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if session is None:
                    raise LicenseError(
                        "Unknown cloud session.",
                        status_code=404,
                        code="session_not_found",
                    )
                if (
                    session["device_id"] != device_id
                    or session["code_id"] != entitlement["code_id"]
                ):
                    raise LicenseError(
                        "This cloud session belongs to another device.",
                        status_code=403,
                        code="session_mismatch",
                    )
                if session["status"] != "active":
                    state = self._cloud_state(
                        connection, entitlement, plan
                    )
                    connection.commit()
                    return {
                        **state,
                        "sessionId": session_id,
                        "active": False,
                        "exhausted": True,
                        "reason": session["status"],
                    }

                period = session["period"]
                current = max(0, int(session["reserved_seconds"]))
                current_period = self._cloud_period(plan, now)
                if period != current_period:
                    # A session open across 00:00 UTC starts the new day with
                    # a fresh allowance. Commit what it used to the old day
                    # and stop billing the boundary gap to either day.
                    if current:
                        self._commit_cloud_seconds(
                            connection,
                            entitlement["code_id"],
                            period,
                            current,
                            now,
                        )
                    current = 0
                    elapsed = 0
                    period = current_period
                    connection.execute(
                        """
                        UPDATE cloud_sessions
                        SET period = ?, reserved_seconds = 0, last_seen_at = ?
                        WHERE id = ?
                        """,
                        (period, iso(now), session_id),
                    )
                else:
                    try:
                        last_seen = parse_iso(session["last_seen_at"])
                        elapsed = int(
                            max(0, (now - last_seen).total_seconds())
                        )
                    except ValueError:
                        elapsed = 0
                    elapsed = min(
                        elapsed, self.settings.max_usage_delta_seconds
                    )

                self._reap_stale_cloud_sessions(
                    connection,
                    entitlement["code_id"],
                    now,
                    exclude_session_id=session_id,
                )
                committed_row = connection.execute(
                    """
                    SELECT COALESCE(SUM(seconds), 0) AS total
                    FROM cloud_usage WHERE code_id = ? AND period = ?
                    """,
                    (entitlement["code_id"], period),
                ).fetchone()
                used = int(committed_row["total"]) if committed_row else 0
                others_row = connection.execute(
                    """
                    SELECT COALESCE(SUM(reserved_seconds), 0) AS total
                    FROM cloud_sessions
                    WHERE code_id = ? AND period = ? AND status = 'active'
                      AND id <> ?
                    """,
                    (entitlement["code_id"], period, session_id),
                ).fetchone()
                other_reserved = (
                    int(others_row["total"]) if others_row else 0
                )
                limit = self._cloud_limit_seconds(plan)
                headroom = max(
                    0, limit - used - other_reserved - current
                )
                charge = min(elapsed, headroom)
                reserved = current + charge
                exhausted = used + other_reserved + reserved >= limit
                connection.execute(
                    """
                    UPDATE cloud_sessions
                    SET reserved_seconds = ?, last_seen_at = ?
                    WHERE id = ?
                    """,
                    (reserved, iso(now), session_id),
                )
                connection.commit()
                total_reserved = other_reserved + reserved
                return {
                    "sessionId": session_id,
                    "period": period,
                    "limitSeconds": limit,
                    "usedSeconds": used,
                    "reservedSeconds": total_reserved,
                    "remainingSeconds": max(
                        0, limit - used - total_reserved
                    ),
                    "active": not exhausted,
                    "exhausted": exhausted,
                    "reason": "cloud_exhausted" if exhausted else None,
                }
            except LicenseError:
                connection.rollback()
                raise
            except Exception:
                connection.rollback()
                raise

    def end_cloud_session(
        self, *, token: str, device_id: str, session_id: str
    ) -> dict[str, Any]:
        _, entitlement, plan = self._gateway_entitlement(token, device_id)
        now = utcnow()
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                session = connection.execute(
                    "SELECT * FROM cloud_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if session is None:
                    raise LicenseError(
                        "Unknown cloud session.",
                        status_code=404,
                        code="session_not_found",
                    )
                if (
                    session["device_id"] != device_id
                    or session["code_id"] != entitlement["code_id"]
                ):
                    raise LicenseError(
                        "This cloud session belongs to another device.",
                        status_code=403,
                        code="session_mismatch",
                    )
                if session["status"] == "active":
                    reserved = max(0, int(session["reserved_seconds"]))
                    # H1: bill the interval between the last heartbeat and socket
                    # close; otherwise a session ending before its first heartbeat
                    # is free, and every session gets its tail free.
                    try:
                        last_seen = parse_iso(session["last_seen_at"])
                        tail = int(max(0, (now - last_seen).total_seconds()))
                    except ValueError:
                        tail = 0
                    tail = min(tail, self.settings.max_usage_delta_seconds)
                    charge = reserved + tail
                    if charge:
                        self._commit_cloud_seconds(
                            connection,
                            entitlement["code_id"],
                            session["period"],
                            charge,
                            now,
                        )
                    connection.execute(
                        """
                        UPDATE cloud_sessions
                        SET status = 'closed', reserved_seconds = 0, ended_at = ?
                        WHERE id = ?
                        """,
                        (iso(now), session_id),
                    )
                state = self._cloud_state(connection, entitlement, plan)
                connection.commit()
                return {
                    **state,
                    "sessionId": session_id,
                    "active": False,
                }
            except LicenseError:
                connection.rollback()
                raise
            except Exception:
                connection.rollback()
                raise

    # --------------------------------------------------------------- helpers
    def _verify_token(self, token: str, device_id: str) -> dict[str, Any]:
        try:
            payload = verify_entitlement(token, self.settings.license_secret)
        except ValueError as exc:
            raise LicenseError(
                str(exc), status_code=401, code="invalid_token"
            ) from exc
        if payload.get("device") != device_id:
            raise LicenseError(
                "This subscription belongs to a different device.",
                status_code=403,
                code="device_mismatch",
            )
        return payload

    def _activation_response(self, entitlement: dict[str, Any]) -> dict[str, Any]:
        plan = get_plan(entitlement["plan_id"])
        if plan is None:
            raise LicenseError("Unknown plan.", code="unknown_plan")
        expires = parse_iso(entitlement["expires_at"])
        token = sign_entitlement(
            {
                "v": 1,
                "sub": entitlement["id"],
                "code": entitlement["code_id"],
                "plan": entitlement["plan_id"],
                "term": entitlement["term"],
                "device": entitlement["device_id"],
                "iat": int(parse_iso(entitlement["starts_at"]).timestamp()),
                "exp": int(expires.timestamp()),
            },
            self.settings.license_secret,
        )
        with self.db.connect() as connection:
            usage = self._usage_payload(
                connection,
                entitlement,
                plan,
                utcnow().date().isoformat(),
            )
            device_row = connection.execute(
                """
                SELECT COUNT(*) AS count FROM entitlements
                WHERE code_id = ? AND status = 'active'
                """,
                (entitlement["code_id"],),
            ).fetchone()
            devices_used = int(device_row["count"]) if device_row else 1
        return {
            "token": token,
            "entitlement": {
                "id": entitlement["id"],
                "planId": plan.id,
                "planName": plan.name,
                "term": entitlement["term"],
                "startsAt": entitlement["starts_at"],
                "expiresAt": entitlement["expires_at"],
                "dailyHours": plan.daily_hours,
                "maxDevices": plan.max_devices,
                "devicesUsed": devices_used,
                "maxWidth": plan.max_width,
                "maxHeight": plan.max_height,
                "maxFps": plan.max_fps,
                "cloudMinutes": plan.cloud_minutes,
                "status": entitlement["status"],
            },
            "usage": usage,
        }

    def _usage_payload(
        self,
        connection: sqlite3.Connection,
        entitlement: dict[str, Any],
        plan: Plan,
        day: str,
    ) -> dict[str, Any]:
        if plan.weekly_hours:
            # Weekly pass: one pool per ISO week, refilled each Monday.
            start = date.fromisoformat(day)
            week_start = (start - timedelta(days=start.weekday())).isoformat()
            row = connection.execute(
                "SELECT COALESCE(SUM(seconds), 0) AS total FROM usage_daily"
                " WHERE code_id = ? AND day >= ?",
                (entitlement["code_id"], week_start),
            ).fetchone()
            used = int(row["total"]) if row else 0
            limit = plan.weekly_hours * 3600
            return {
                "day": day,
                "usedSeconds": used,
                "limitSeconds": limit,
                "remainingSeconds": max(0, limit - used),
            }
        if plan.is_lifetime:
            # Lifetime total across every day — once exhausted, it's gone forever.
            total_row = connection.execute(
                "SELECT COALESCE(SUM(seconds), 0) AS total FROM usage_daily"
                " WHERE code_id = ?",
                (entitlement["code_id"],),
            ).fetchone()
            used = int(total_row["total"]) if total_row else 0
            limit = plan.daily_hours * 3600
            return {
                "day": day,
                "usedSeconds": used,
                "limitSeconds": limit,
                "remainingSeconds": max(0, limit - used),
            }
        row = connection.execute(
            "SELECT seconds FROM usage_daily WHERE code_id = ? AND day = ?",
            (entitlement["code_id"], day),
        ).fetchone()
        used = int(row["seconds"]) if row else 0
        limit = plan.daily_hours * 3600
        return {
            "day": day,
            "usedSeconds": used,
            "limitSeconds": limit,
            "remainingSeconds": max(0, limit - used),
        }


    def _currency(self, provider: str) -> str:
        if provider == "paystack":
            return self.settings.paystack_currency
        if provider == "flutterwave":
            return self.settings.flutterwave_currency
        return "NGN"


def _plans() -> list[Plan]:
    try:
        from .plans import PLANS
    except (ImportError, ValueError):
        from plans import PLANS

    return list(PLANS.values())


def _row(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}
