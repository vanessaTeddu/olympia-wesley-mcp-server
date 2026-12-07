"""The bundle web app's JSON API: login, session, product lookup, validate and confirm.

The browser holds an opaque session cookie. The portal token stays in the server-side session. Changing requests need
the session's CSRF token in the X-CSRF-Token header, and a browser Origin that matches this application.
A bundle is created only from a review: the exact bundle the portal validated and the user was shown.
"""

import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.exceptions import HTTPException as StarletteHTTPException

from bundle_app.config import AppSettings
from bundle_app.sessions import RateLimiter, Session, SessionStore
from bundles.draft import BundleSpec
from portal.client import (
    BundlePage,
    PortalAuthError,
    PortalClient,
    PortalError,
    PortalUnavailable,
    ProductOptions,
    ProductPage,
    ValidationResult,
    require_current_rules,
    validation_from_refusal,
)

log = logging.getLogger("bundle_app")

COOKIE = "bundle_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_BODY_BYTES = 65_536
LOGINS_PER_WINDOW = 20
LOGIN_WINDOW_SECONDS = 600
MIN_SESSION_SECONDS = 60


# ---- errors


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def error_response(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    return JSONResponse({"error": error}, status_code=status)


# ---- request and response shapes


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, Field(min_length=1, max_length=255)]
    password: Annotated[SecretStr, Field(min_length=1, max_length=1000)]  # SecretStr keeps it out of reprs and logs


class ConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_id: Annotated[str, Field(min_length=1, max_length=64)]


class SessionView(BaseModel):
    authenticated: bool
    environment: str
    user: dict[str, Any] | None = None
    csrf_token: str | None = None
    expires_at: float | None = None


class ReviewView(BaseModel):
    """What the user reviews. review_id is None when the bundle has errors, because there is nothing to confirm."""

    review_id: str | None
    environment: str
    valid: bool
    errors: list[dict[str, Any]]
    warnings: list[dict[str, Any]]
    duplicates: list[dict[str, Any]]
    summary: dict[str, Any] | None
    bundle: BundleSpec


class CreatedView(BaseModel):
    review_id: str
    environment: str
    product_id: int
    name: str
    active: bool
    replayed: bool
    warnings: list[dict[str, Any]]
    bundle: dict[str, Any]
    note: str


# ---- request body limit: bodies are small, so read the whole body first and refuse anything over the limit


class BodyLimit:
    def __init__(self, app: Callable, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        messages, size = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":  # the client went away
                await self.app(scope, receive, send)
                return
            messages.append(message)
            size += len(message.get("body", b""))
            if size > self.limit:
                await error_response(413, "body_too_large", "The request body is too large.")(scope, receive, send)
                return
            if not message.get("more_body"):
                break
        replay = iter(messages)

        async def replayed_receive():
            return next(replay, {"type": "http.request", "body": b"", "more_body": False})

        await self.app(scope, replayed_receive, send)


# ---- the app


def create_app(portal: PortalClient, settings: AppSettings, clock: Callable[[], float] = time.time) -> FastAPI:
    environment = settings.environment
    store = SessionStore(settings.session_idle_seconds, settings.max_sessions, clock)
    login_limiter = RateLimiter(LOGINS_PER_WINDOW, LOGIN_WINDOW_SECONDS, clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await portal.aclose()

    app = FastAPI(title="Product Bundle Builder", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimit, limit=MAX_BODY_BYTES)

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Portal-Environment"] = environment
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # -- errors

    @app.exception_handler(ApiError)
    async def api_error(_: Request, error: ApiError) -> JSONResponse:
        return error_response(error.status, error.code, error.message, error.details)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, error: RequestValidationError) -> JSONResponse:
        # Only where and why. The submitted values (a password, for one) are never echoed back.
        details = [{"field": ".".join(str(p) for p in e["loc"] if p != "body"), "message": e["msg"]} for e in error.errors()]
        return error_response(422, "invalid_input", "The request is not valid.", {"errors": details})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, error: StarletteHTTPException) -> JSONResponse:
        return error_response(error.status_code, "not_found" if error.status_code == 404 else "http_error", str(error.detail))

    @app.exception_handler(PortalAuthError)
    async def portal_auth_error(request: Request, _: PortalAuthError) -> JSONResponse:
        # The portal no longer accepts this token (expired, or logged out elsewhere): end the session here too.
        store.delete(request.cookies.get(COOKIE))
        response = error_response(401, "session_expired", "Your portal session has expired. Log in again.")
        response.delete_cookie(COOKIE, path="/")
        return response

    @app.exception_handler(PortalError)
    async def portal_error(_: Request, error: PortalError) -> JSONResponse:
        if isinstance(error, PortalUnavailable) or error.status is None:
            status = 502
        elif 400 <= error.status < 500 or error.status == 503:
            status = error.status
        else:
            status = 502
        return error_response(status, error.code, error.message, error.details)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, error: Exception) -> JSONResponse:
        log.error("Unhandled %s in %s", type(error).__name__, "request")  # type only: messages can hold user data
        return error_response(500, "internal_error", "Something went wrong. Nothing was changed unless a result said so.")

    # -- request guards

    def check_origin(request: Request) -> None:
        """A browser sends Origin on every changing request. It must be this application (or an allowed origin)."""
        origin = request.headers.get("origin")
        if origin is None:  # not a browser (curl, a test client)
            return
        if urlsplit(origin).netloc == request.headers.get("host", "") and origin != "null":
            return
        if origin.rstrip("/") in settings.allowed_origins:
            return
        raise ApiError(403, "forbidden_origin", "This request did not come from this application.")

    async def current_session(request: Request) -> Session:
        session = store.get(request.cookies.get(COOKIE))
        if session is None:
            raise ApiError(401, "not_logged_in", "Log in to continue.")
        if request.method not in SAFE_METHODS:
            check_origin(request)
            sent = request.headers.get("x-csrf-token", "")
            if not secrets.compare_digest(sent.encode(), session.csrf_token.encode()):
                raise ApiError(403, "csrf_failed", "The request is missing or has an invalid CSRF token.")
        return session

    Authed = Annotated[Session, Depends(current_session)]

    # -- session

    @app.get("/api/session")
    async def session_info(request: Request) -> SessionView:
        session = store.get(request.cookies.get(COOKIE))
        if session is None:
            return SessionView(authenticated=False, environment=environment)
        return SessionView(
            authenticated=True, environment=environment, user=session.user,
            csrf_token=session.csrf_token, expires_at=session.expires_at,
        )

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response) -> SessionView:
        check_origin(request)
        client = request.client.host if request.client else "unknown"
        if not login_limiter.allow(client):
            raise ApiError(429, "rate_limited", "Too many login attempts. Try again later.")
        # A new login always gets a new session id, so an id planted before login is never reused.
        store.delete(request.cookies.get(COOKIE))
        try:
            result = await portal.login(body.username, body.password.get_secret_value())
        except PortalAuthError as error:
            raise ApiError(401, error.code, error.message) from error
        except PortalError as error:
            if error.status == 423:
                raise ApiError(423, "account_locked", error.message) from error
            raise
        lifetime = max(MIN_SESSION_SECONDS, result.expires_in)
        session_id, session = store.create(result.access_token, result.user, lifetime)
        response.set_cookie(
            COOKIE, session_id, max_age=lifetime, httponly=True, secure=settings.cookie_secure, samesite="strict", path="/"
        )
        return SessionView(
            authenticated=True, environment=environment, user=session.user,
            csrf_token=session.csrf_token, expires_at=session.expires_at,
        )

    @app.post("/api/logout", status_code=204)
    async def logout(request: Request, session: Authed) -> Response:
        try:
            await portal.logout(session.token)
        except PortalError:
            pass  # the portal's session ends on its own; ours ends now
        store.delete(request.cookies.get(COOKIE))
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path="/")
        return response

    # -- lookups (read only)

    @app.get("/api/options")
    async def options(session: Authed) -> ProductOptions:
        return await portal.product_options(session.token)

    @app.get("/api/products")
    async def products(
        session: Authed,
        q: Annotated[str | None, Query(max_length=100)] = None,
        location_id: Annotated[int | None, Query(ge=1)] = None,
        category_id: Annotated[int | None, Query(ge=1)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> ProductPage:
        return await portal.search_products(
            session.token, q=q, location_id=location_id, category_id=category_id, limit=limit, offset=offset
        )

    @app.get("/api/bundles")
    async def bundles(
        session: Authed,
        q: Annotated[str | None, Query(max_length=100)] = None,
        status: Literal["all", "active", "inactive"] = "all",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> BundlePage:
        return await portal.list_bundles(session.token, q=q, status=status, limit=limit, offset=offset)

    @app.get("/api/bundles/{product_id}")
    async def bundle(product_id: Annotated[int, Path(ge=1)], session: Authed) -> dict[str, Any]:
        return await portal.get_bundle(session.token, product_id)

    # -- validate and confirm

    def review_view(session: Session, spec: BundleSpec, result: ValidationResult) -> ReviewView:
        result = require_current_rules(result)
        valid = result.valid and result.validation_hash is not None
        review = session.add_review(spec, result.validation_hash) if valid else None
        return ReviewView(
            review_id=review.review_id if review else None, environment=environment, valid=valid,
            errors=result.errors, warnings=result.warnings, duplicates=result.duplicates,
            summary=result.summary, bundle=spec,
        )

    @app.post("/api/bundles/validate")
    async def validate(spec: BundleSpec, session: Authed) -> ReviewView:
        """Dry run with the portal. Writes nothing. A valid bundle comes back with a review_id to confirm."""
        return review_view(session, spec, await portal.validate_bundle(session.token, spec.to_portal()))

    @app.post("/api/bundles", status_code=201)
    async def confirm(body: ConfirmBody, response: Response, session: Authed) -> CreatedView:
        """Create the reviewed bundle in the portal, as an inactive product. Repeating the call returns the same bundle."""
        review = session.reviews.get(body.review_id)
        if review is None:
            raise ApiError(404, "review_not_found", "That review does not exist or has expired. Validate the bundle again.")
        async with review.lock:
            if review.created is not None:
                response.status_code = 200
                return CreatedView(**{**review.created, "replayed": True})
            try:
                created = await portal.create_bundle(session.token, review.spec.to_portal(), review.validation_hash)
            except PortalError as error:
                result = validation_from_refusal(error)
                if result is None:
                    raise
                result = require_current_rules(result)
                # Nothing was created, and the old approval must not be reused.
                session.reviews.pop(review.review_id, None)
                if result.valid:
                    refreshed = review_view(session, review.spec, result)
                    raise ApiError(
                        409, "validation_changed",
                        "The bundle changed since it was reviewed, so nothing was created. Review the updated bundle and confirm again.",
                        {"review": refreshed.model_dump(mode="json")},
                    ) from error
                raise ApiError(
                    422, "validation_failed", "The bundle no longer passes validation, so nothing was created.",
                    {"errors": result.errors, "warnings": result.warnings},
                ) from error

            view = CreatedView(
                review_id=review.review_id, environment=environment,
                product_id=int(created.bundle["product_id"]), name=str(created.bundle.get("name", "")),
                active=bool(created.bundle.get("active", False)), replayed=created.replayed,
                warnings=created.warnings, bundle=created.bundle,
                note=f"Saved in the {environment} portal as an inactive product. "
                "Staff must review it, activate it and assign it to accounts in the portal before it can be ordered.",
            )
            review.created = view.model_dump(mode="json")
            return view

    return app
