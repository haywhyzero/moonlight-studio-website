"""FastAPI application for the Moonlight Studio website and license API.

Run locally:
    uvicorn server.app:app --reload --port 8787

The default configuration uses the `mock` payment provider so the full
purchase -> code -> activation flow can be exercised without live keys.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

try:
    from .config import SERVER_DIR, Settings, load_settings
    from .db import Database
    from .payments import PaymentError, PaymentVerification, build_payment_provider
    from .plans import TERMS, get_plan, price_ngn
    from .security import constant_time_equals, iso, utcnow
    from .service import LicenseError, LicenseService
except (ImportError, ValueError):
    from config import SERVER_DIR, Settings, load_settings
    from db import Database
    from payments import PaymentError, PaymentVerification, build_payment_provider
    from plans import TERMS, get_plan, price_ngn
    from security import constant_time_equals, iso, utcnow
    from service import LicenseError, LicenseService

TEMPLATES_DIR = SERVER_DIR / "templates"
STATIC_DIR = SERVER_DIR / "static"


class ActivationRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    deviceId: str = Field(min_length=1, max_length=128)
    deviceName: str = Field(default="", max_length=120)


class RefreshRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    deviceId: str = Field(min_length=1, max_length=128)


class UsageRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    deviceId: str = Field(min_length=1, max_length=128)
    eventId: str = Field(min_length=1, max_length=96)
    seconds: int = Field(ge=0, le=3600)


class DeactivateRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    deviceId: str = Field(min_length=1, max_length=128)


class GatewayEntitlementRequest(BaseModel):
    """Server-to-server call from the JoyAI gateway.

    The bearer entitlement is the same signed device token the desktop app
    already stores; the gateway never sees `LICENSE_SECRET`.
    """

    token: str = Field(min_length=1, max_length=4096)
    deviceId: str = Field(min_length=1, max_length=128)


class GatewaySessionRequest(GatewayEntitlementRequest):
    sessionId: str = Field(min_length=1, max_length=128)


# M9: payment providers post small JSON bodies; anything larger is
# rejected before buffering it for HMAC verification.
MAX_WEBHOOK_BYTES = 64 * 1024

def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    settings.validate_for_startup()
    database = Database(
        settings.database_path,
        remote_url=settings.turso_database_url,
        auth_token=settings.turso_auth_token,
    )
    database.initialize()
    service = LicenseService(database, settings)
    try:
        service.purge_stale_pending_orders()
    except Exception:  # noqa: BLE001 - cleanup must not block startup
        pass

    app = FastAPI(
        title="Moonlight Studio License Service",
        version="1.0.0",
        docs_url="/api/docs" if not settings.is_production else None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.service = service

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["price_ngn"] = price_ngn
    templates.env.globals["now"] = lambda: utcnow()
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def context(request: Request, **extra: Any) -> dict[str, Any]:
        ready, reason = settings.payment_ready()
        return {
            "request": request,
            "plans": service.plan_payloads(),
            "terms": TERMS,
            "download_url": settings.download_url,
            "payment_provider": settings.payment_provider,
            "payment_ready": ready,
            "payment_reason": reason,
            "website_url": settings.website_url,
            "year": datetime.now(timezone.utc).year,
            "current_path": request.url.path,
            **extra,
        }

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'",
        )
        if settings.is_production:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        # M10: pages that render the activation code or accept the buds
        # secret must never be cached; claim/token query strings also stay
        # out of shared caches.
        path = request.url.path
        if (
            path in {"/checkout/success", "/mock/pay", "/buds"}
            or "claim" in request.query_params
            or "token" in request.query_params
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.exception_handler(LicenseError)
    async def license_error_handler(request: Request, exc: LicenseError):
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"detail": exc.message, "code": exc.code},
                status_code=exc.status_code,
            )
        return templates.TemplateResponse(
            "error.html",
            context(
                request,
                title="Something went wrong",
                message=exc.message,
                status_code=exc.status_code,
            ),
            status_code=exc.status_code,
        )

    @app.exception_handler(PaymentError)
    async def payment_error_handler(request: Request, exc: PaymentError):
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"detail": str(exc), "code": "payment_error"}, status_code=502
            )
        return templates.TemplateResponse(
            "error.html",
            context(
                request,
                title="Payment unavailable",
                message=str(exc),
                status_code=502,
            ),
            status_code=502,
        )

    # ---------------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse("index.html", context(request))

    @app.get("/pricing", response_class=HTMLResponse)
    async def pricing(request: Request):
        return templates.TemplateResponse("pricing.html", context(request))

    @app.get("/requirements", response_class=HTMLResponse)
    async def requirements_page(request: Request):
        return templates.TemplateResponse("requirements.html", context(request))

    @app.get("/tutorial", response_class=HTMLResponse)
    async def tutorial_page(request: Request):
        return templates.TemplateResponse("tutorial.html", context(request))

    @app.get("/activate", response_class=HTMLResponse)
    async def activate_page(request: Request):
        return templates.TemplateResponse("activate.html", context(request))

    @app.get("/buds", response_class=HTMLResponse)
    async def buds_page(request: Request):
        # Return 404 to avoid leaking that this path exists.
        # Access requires the shared secret token in a cookie or query param.
        provided = (
            request.query_params.get("token")
            or request.cookies.get("buds_token")
        )
        token = settings.buds_access_token
        # Low: constant-time compare for the shared secret.
        if not token or not constant_time_equals(provided or "", token):
            raise LicenseError(
                "Page not found.",
                status_code=404,
                code="not_found",
            )
        buds_plans = service.plan_payloads(include_single_use=True)
        buds_plans = [p for p in buds_plans if p["isSingleUse"]]
        response = templates.TemplateResponse(
            "buds.html",
            context(request, buds_plans=buds_plans),
        )
        # Persist access token in a cookie so the user doesn't need ?token=
        # on every navigation (30-day sliding window).
        response.set_cookie(
            "buds_token",
            token,
            max_age=60 * 60 * 24 * 30,
            httponly=True,
            samesite="lax",
            secure=settings.is_production,
        )
        # Belt-and-suspenders: also set the HTTP header (Cloudflare respects it).
        response.headers["X-Robots-Tag"] = "noindex, nofollow, nosnippet, noarchive"
        return response


    @app.get("/download/windows")
    async def download_windows(request: Request):
        if not settings.download_url:
            raise LicenseError(
                "The Windows build is not published yet. Check back soon.",
                status_code=404,
                code="download_unavailable",
            )
        # A download click lands on the setup guide first; the guide passes
        # ?direct=1 to reach the file.
        if request.query_params.get("direct") != "1":
            return RedirectResponse("/tutorial#install", status_code=302)
        return RedirectResponse(settings.download_url, status_code=307)

    @app.post("/checkout")
    async def checkout(
        request: Request,
        plan_id: str = Form(...),
        term: str = Form(...),
        email: str = Form(...),
    ):
        service.check_rate_limit(
            scope="checkout",
            key=_client_ip(request, settings),
            limit=settings.checkout_attempts_per_hour,
        )
        # M3: private Buds (single-use) plans must not be purchasable
        # through the public /checkout route without the buds token that
        # gates /buds.
        plan = get_plan(plan_id)
        if plan is not None and plan.is_single_use:
            buds_token = settings.buds_access_token
            provided = (
                request.query_params.get("token")
                or request.cookies.get("buds_token")
                or ""
            )
            if not buds_token or not constant_time_equals(provided, buds_token):
                raise LicenseError("Choose a valid plan.", code="unknown_plan")
        order, claim = service.create_order(
            plan_id=plan_id,
            term=term,
            email=email,
            provider=settings.payment_provider,
        )
        try:
            url = service.checkout_url(order, claim)
        except LicenseError:
            # Keep the order out of the way if the provider is unavailable.
            raise
        return RedirectResponse(url, status_code=303)

    @app.get("/mock/pay", response_class=HTMLResponse)
    async def mock_pay_page(request: Request, reference: str, claim: str):
        if not settings.is_mock_payments:
            raise LicenseError("Mock payments are disabled.", status_code=404)
        order = service.get_order(reference)
        if order is None or _order_for_claim(service, claim, reference) is None:
            raise LicenseError("Order not found.", status_code=404)
        return templates.TemplateResponse(
            "mock_pay.html",
            context(
                request,
                title="Test payment",
                order=order,
                plan=get_plan(order["plan_id"]),
                claim=claim,
                reference=reference,
            ),
        )

    @app.post("/mock/pay")
    async def mock_pay(reference: str = Form(...), claim: str = Form(...)):
        if not settings.is_mock_payments:
            raise LicenseError("Mock payments are disabled.", status_code=404)
        order = service.get_order(reference)
        if order is None or _order_for_claim(service, claim, reference) is None:
            raise LicenseError("Order not found.", status_code=404)
        service.mark_paid(
            PaymentVerification(
                success=True,
                reference=reference,
                amount_kobo=0,
                currency=order["currency"],
                event_id=f"mock:{reference}",
                raw={"provider": "mock"},
            ),
            provider_name="mock",
        )
        return RedirectResponse(
            f"/checkout/success?claim={claim}", status_code=303
        )

    @app.get("/payment/callback")
    async def payment_callback(
        request: Request,
        provider: str = "",
        claim: str = "",
        reference: str = "",
        trxref: str = "",
        tx_ref: str = "",
    ):
        chosen = provider or settings.payment_provider
        if chosen != settings.payment_provider:
            raise LicenseError("Payment provider mismatch.", code="provider_mismatch")
        resolved = reference or trxref or tx_ref
        if not resolved:
            raise LicenseError("The payment reference is missing.", code="missing_reference")
        # M8: validate the reference shape before any outbound call; an
        # unvalidated reference turned every callback hit into a provider
        # request and could stall the event loop.
        if not re.fullmatch(r"ml_[0-9a-f]{32}", resolved):
            raise LicenseError(
                "Unknown payment reference.",
                status_code=404,
                code="unknown_reference",
            )
        try:
            await run_in_threadpool(
                service.verify_and_fulfill,
                reference=resolved, provider_name=settings.payment_provider,
            )
        except LicenseError as exc:
            if claim:
                return RedirectResponse(
                    f"/checkout/success?claim={claim}", status_code=303
                )
            raise exc
        if not claim:
            raise LicenseError(
                "The order claim is missing. Open the link from checkout again.",
                code="missing_claim",
            )
        return RedirectResponse(f"/checkout/success?claim={claim}", status_code=303)

    @app.get("/checkout/success", response_class=HTMLResponse)
    async def checkout_success(request: Request, claim: str):
        order = service.get_order_by_claim(claim)
        if order is None:
            raise LicenseError(
                "This checkout link is invalid or has expired.",
                status_code=404,
                code="unknown_claim",
            )
        if order["status"] != "paid" and not settings.is_mock_payments:
            # The webhook may be a little faster than the browser redirect.
            try:
                await run_in_threadpool(
                    service.verify_and_fulfill,
                    reference=order["reference"],
                    provider_name=settings.payment_provider,
                )
                order = service.get_order_by_claim(claim) or order
            except LicenseError:
                pass
        paid = order["status"] == "paid"
        if paid:
            service.ensure_code_for_order(order)
            service.send_receipt_if_needed(order)
        code = service.code_for_order(order) if paid else ""
        return templates.TemplateResponse(
            "success.html",
            context(
                request,
                title="Your subscription code" if paid else "Confirming payment",
                order=order,
                plan=get_plan(order["plan_id"]),
                code=code,
                paid=paid,
                claim=claim,
            ),
            status_code=200 if paid else 202,
        )

    # ------------------------------------------------------------------ api
    @app.get("/api/plans")
    async def api_plans():
        return {"plans": service.plan_payloads()}

    @app.post("/api/v1/activate")
    async def api_activate(payload: ActivationRequest, request: Request):
        service.check_rate_limit(
            scope="activate",
            key=_client_ip(request, settings),
            limit=settings.activation_attempts_per_hour,
        )
        return service.activate(
            code=payload.code,
            device_id=payload.deviceId,
            device_name=payload.deviceName,
        )

    @app.post("/api/v1/refresh")
    async def api_refresh(payload: RefreshRequest):
        return service.refresh(token=payload.token, device_id=payload.deviceId)

    @app.post("/api/v1/usage")
    async def api_usage(payload: UsageRequest):
        return service.record_usage(
            token=payload.token,
            device_id=payload.deviceId,
            event_id=payload.eventId,
            seconds=payload.seconds,
        )

    @app.post("/api/v1/deactivate")
    async def api_deactivate(payload: DeactivateRequest):
        """Remove this device from the subscription and free its slot."""
        return service.deactivate(token=payload.token, device_id=payload.deviceId)

    # ------------------------------------------------------ gateway (server)
    # These endpoints are called by the JoyAI gateway on the GPU host, never by
    # the desktop app. They are gated by a separate `GATEWAY_SECRET` so the
    # gateway can validate entitlements without receiving `LICENSE_SECRET`.

    def _require_gateway(request: Request) -> None:
        secret = settings.gateway_secret
        if not secret:
            # Match the /buds behaviour: a disabled feature looks absent.
            raise LicenseError("Not found.", status_code=404, code="not_found")
        supplied = request.headers.get("x-gateway-secret", "")
        if not supplied or not constant_time_equals(supplied, secret):
            raise LicenseError(
                "Gateway authentication failed.",
                status_code=401,
                code="gateway_unauthorized",
            )

    @app.post("/api/v1/gateway/validate")
    async def gateway_validate(payload: GatewayEntitlementRequest, request: Request):
        _require_gateway(request)
        return service.validate_gateway_entitlement(
            token=payload.token, device_id=payload.deviceId
        )

    @app.post("/api/v1/gateway/session/start")
    async def gateway_session_start(payload: GatewaySessionRequest, request: Request):
        _require_gateway(request)
        return service.start_cloud_session(
            token=payload.token,
            device_id=payload.deviceId,
            session_id=payload.sessionId,
        )

    @app.post("/api/v1/gateway/session/heartbeat")
    async def gateway_session_heartbeat(
        payload: GatewaySessionRequest, request: Request
    ):
        _require_gateway(request)
        return service.heartbeat_cloud_session(
            token=payload.token,
            device_id=payload.deviceId,
            session_id=payload.sessionId,
        )

    @app.post("/api/v1/gateway/session/end")
    async def gateway_session_end(payload: GatewaySessionRequest, request: Request):
        _require_gateway(request)
        return service.end_cloud_session(
            token=payload.token,
            device_id=payload.deviceId,
            session_id=payload.sessionId,
        )

    @app.get("/api/v1/health")
    async def api_health():
        # Low: the public health endpoint must not disclose the
        # storage backend, payment provider, or readiness detail.
        # Operators watch /healthz; this stays for uptime checks.
        return {"status": "ok"}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    # ------------------------------------------------------------- webhooks
    @app.post("/webhooks/paystack")
    async def paystack_webhook(request: Request):
        if settings.payment_provider != "paystack":
            raise LicenseError("Paystack is not enabled.", status_code=404)
        # M9: reject oversized bodies before buffering them;
        # HMAC verification happens after the read.
        if int(request.headers.get("content-length") or 0) > MAX_WEBHOOK_BYTES:
            raise LicenseError("Webhook body too large.", status_code=413)
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            raise LicenseError("Webhook body too large.", status_code=413)
        provider = build_payment_provider(settings)
        verification = provider.parse_webhook(request.headers, body)
        if verification is None:
            return {"status": "ignored"}
        service.record_webhook(
            event_id=f"paystack:{verification.event_id}",
            provider="paystack",
            payload=body,
        )
        service.mark_paid(verification, provider_name="paystack")
        return {"status": "ok"}

    @app.post("/webhooks/flutterwave")
    async def flutterwave_webhook(request: Request):
        if settings.payment_provider != "flutterwave":
            raise LicenseError("Flutterwave is not enabled.", status_code=404)
        # M9: reject oversized bodies before buffering them;
        # HMAC verification happens after the read.
        if int(request.headers.get("content-length") or 0) > MAX_WEBHOOK_BYTES:
            raise LicenseError("Webhook body too large.", status_code=413)
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            raise LicenseError("Webhook body too large.", status_code=413)
        provider = build_payment_provider(settings)
        verification = provider.parse_webhook(request.headers, body)
        if verification is None:
            return {"status": "ignored"}
        service.record_webhook(
            event_id=f"flutterwave:{verification.event_id}",
            provider="flutterwave",
            payload=body,
        )
        service.mark_paid(verification, provider_name="flutterwave")
        return {"status": "ok"}

    return app


def _client_ip(request: Request, settings: Settings) -> str:
    """Best-effort caller identity for throttling.

    `X-Forwarded-For` is only read when TRUST_PROXY_HEADERS is on, because a
    direct client can set that header freely. Enable it only behind a proxy
    that overwrites the header with the real peer address.
    """
    if settings.trust_proxy_headers:
     # M7: prefer CF-Connecting-IP (Cloudflare overwrites it, so a
     # client cannot smuggle one through the proxy) and otherwise take
     # the RIGHTMOST XFF entry — appended by the trusted proxy.
     # Leftmost entries are attacker-controlled. Direct hits to the
     # origin can still spoof either header; keep the origin reachable
     # only through Cloudflare.
     cloudflare = request.headers.get("cf-connecting-ip", "").strip()
     if cloudflare:
      return cloudflare[:64]
     forwarded = request.headers.get("x-forwarded-for", "")
     if forwarded:
      parts = [
       part.strip()
       for part in forwarded.split(",")
       if part.strip()
      ]
      if parts:
       return parts[-1][:64]
    return request.client.host if request.client else "unknown"



def _order_for_claim(
    service: LicenseService, claim: str, reference: str
) -> dict[str, Any] | None:
    """Require a mock-payment link's claim to belong to its reference."""
    order = service.get_order_by_claim(claim)
    if order is None or order["reference"] != reference:
        return None
    return order


app = create_app()
