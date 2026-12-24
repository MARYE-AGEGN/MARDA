import os

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from backend.core.config import Settings
from backend.security.guardrails import SlidingWindowRateLimiter, is_allowed_local_host
from backend.security.origin import is_allowed_local_origin


class LocalSecurityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, settings: Settings) -> None:
        super().__init__(app)
        self._settings = settings
        self._limiter = SlidingWindowRateLimiter()

    @staticmethod
    def _record_security_event(request: Request, event_type: str, reason: str, *, client_host: str) -> None:
        guard = getattr(request.app.state, "security_guard", None)
        if guard is None:
            return
        try:
            guard.record_auth_event(
                event_type=event_type,
                actor=client_host,
                detail=f"{request.method} {request.url.path} — {reason}",
                suspicious=True,
                risk_reason=reason,
            )
        except Exception:  # noqa: BLE001
            pass

    async def dispatch(self, request: Request, call_next) -> Response:
        client_host = (request.client.host if request.client else "local").strip() or "local"
        path = request.url.path
        blocked_response: Response | None = None

        if not is_allowed_local_host(request.headers.get("host"), self._settings.port):
            self._record_security_event(request, "host_header_blocked", "Blocked disallowed Host header (DNS rebinding guard)", client_host=client_host)
            blocked_response = Response(
                content='{"detail":"Request host is not allowed."}',
                status_code=403,
                media_type="application/json",
            )
        elif (
            path.startswith("/api/v1/")
            and path != "/api/v1/social-hub/webhooks/whatsapp"
            and not path.startswith("/api/v1/company-desk/public/intake/")
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and not is_allowed_local_origin(
                request.headers.get("origin"),
                self._settings.port,
            )
        ):
            self._record_security_event(request, "origin_blocked", "Blocked cross-origin state-changing API request", client_host=client_host)
            blocked_response = Response(
                content='{"detail":"Request origin is not allowed."}',
                status_code=403,
                media_type="application/json",
            )
        elif path.startswith("/api/v1/") and not os.getenv("PYTEST_CURRENT_TEST"):
            if path == "/api/v1/session" and request.method == "POST":
                if not self._limiter.allow(f"session:{client_host}", 30, 60.0):
                    self._record_security_event(request, "rate_limit_blocked", "Session sign-in rate limit exceeded", client_host=client_host)
                    blocked_response = Response(
                        content='{"detail":"Too many sign-in attempts. Please wait a minute."}',
                        status_code=429,
                        media_type="application/json",
                    )
            elif path.startswith("/api/v1/company-desk/public/intake/") and request.method == "POST":
                if not self._limiter.allow(f"intake:{client_host}", 45, 60.0):
                    self._record_security_event(request, "rate_limit_blocked", "Public website intake rate limit exceeded", client_host=client_host)
                    blocked_response = Response(
                        content='{"detail":"Rate limit exceeded for public intake."}',
                        status_code=429,
                        media_type="application/json",
                    )
            elif not self._limiter.allow(f"api:{client_host}", 600, 60.0):
                blocked_response = Response(
                    content='{"detail":"Too many local API requests."}',
                    status_code=429,
                    media_type="application/json",
                )

        if blocked_response is not None:
            response = blocked_response
        else:
            response = await call_next(request)

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), payment=(), usb=(), camera=(self), microphone=(self)"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self' data:; "
            "media-src 'self' blob:; "
            "connect-src 'self' "
            f"ws://127.0.0.1:{self._settings.port} "
            f"ws://localhost:{self._settings.port}; "
            "base-uri 'self'; "
            "frame-ancestors 'none'; "
            "form-action 'self'"
        )
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response
