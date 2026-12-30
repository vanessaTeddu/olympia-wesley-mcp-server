"""Call the portal's /mcp REST API on behalf of one user.

This is the only module that talks to the portal over HTTP. Every call takes the
caller's own portal token, so one user's token is never shared with another user.
The token is validated before it is sent and never appears in an error message.
"""

import hashlib
import json
import os
import re
from datetime import date, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

# The portal issues 64 hex characters. Checking the shape also keeps odd characters out of the header.
TOKEN_PATTERN = re.compile(r"[a-f0-9]{64}")
DEFAULT_TIMEOUT_SECONDS = 20.0


# ---- errors


class PortalError(Exception):
    """The portal refused a request or answered in a way we could not use."""

    def __init__(
        self, code: str, message: str, *, status: int | None = None, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        # The portal's error details: for example the validation errors (422) or the current summary and hash (409).
        self.details = details or {}


class PortalAuthError(PortalError):
    """The token is missing, malformed, expired or revoked. The user must log in again."""


class PortalUnavailable(PortalError):
    """The portal could not be reached, timed out, or did not answer with its JSON format."""


# ---- response models. Extra fields are ignored so a portal that adds fields does not break the server.


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class PortalProduct(_Model):
    product_id: int
    name: str
    label_name: str = ""
    location_id: int
    dispense_size: str = ""
    concentration: str = ""
    category_id: int = 0
    active: bool
    visibility: str = ""
    controlled: int = 0
    cold_ship: bool = False
    kit_component_only: bool = False
    sell: str | float | None = None
    compounding_type: str = ""  # "503A" or "503B"; empty from a portal that does not send it yet
    is_supply: bool = False


class ProductPage(_Model):
    items: list[PortalProduct]
    total: int
    limit: int
    offset: int


class BundleListItem(_Model):
    product_id: int
    name: str
    label_name: str = ""
    active: bool
    orderable: bool = False
    default_product: bool = False
    visibility: str = ""
    location_id: int | None = None
    sell: str | float | None = None
    component_count: int = 0
    # When the bundle was created, in the portal's time zone. None from a portal that does not send it yet.
    created_at: datetime | None = None


class BundlePage(_Model):
    items: list[BundleListItem]
    total: int
    limit: int
    offset: int


class OptionRow(_Model):
    id: int
    name: str


class ProductOptions(_Model):
    categories: list[OptionRow] = []
    locations: list[OptionRow] = []
    units: list[OptionRow] = []
    storage_instructions: list[OptionRow] = []


class ValidationResult(_Model):
    """Result of a dry run. `summary` is the portal's description of what would be created; it is passed through as sent."""

    valid: bool
    validation_hash: str | None = None
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None


class BundleComponent(_Model):
    product_id: int
    quantity: int
    name: str = ""
    location_id: int | None = None
    active: bool | None = None


class BundleDetail(BaseModel):
    """One bundle as GET /mcp/bundles/{id} returns it. Fields the portal adds later are kept, not dropped."""

    model_config = ConfigDict(extra="allow")

    product_id: int
    name: str
    category_id: int | None = None
    category_name: str = ""
    location_id: int | None = None
    visibility: str = ""
    active: bool
    orderable: bool | None = None
    sell: str | float | None = None
    cost: str | float | None = None
    assigned_accounts: int | None = None
    compounding_type: str | None = None
    restricted_states: list[str] | None = None  # None: the portal did not say, which is not "no restrictions"
    components: list[BundleComponent] = []


class CreatedBundle(_Model):
    created: bool
    replayed: bool
    bundle: dict[str, Any]
    warnings: list[dict[str, Any]] = []
    validation_hash: str | None = None


class LoginResult(_Model):
    access_token: str
    expires_in: int
    user: dict[str, Any]


# ---- reports


class Reseller(_Model):
    id: int
    name: str
    clinic: str = ""
    username: str = ""


class ResellerList(_Model):
    items: list[Reseller]
    total: int


class ReportTotals(_Model):
    sold: float
    cost: float
    difference: float


class PromoSummary(_Model):
    """Promo discounts on the orders in a commission report. The money is None when the portal does not show this
    user totals; the counts are always sent."""

    order_count: int
    code_count: int
    estimated_orders: int = 0  # orders whose per-line split is approximate
    total_discount: float | None = None
    total_after_promo: float | None = None


class CommissionReport(_Model):
    """Summary of the Reseller Commission Report. The rows stay in the portal, in the Excel file at download_path."""

    reseller: Reseller
    from_date: date = Field(validation_alias="from")
    to_date: date = Field(validation_alias="to")
    row_count: int
    totals: ReportTotals | None = None  # None: the portal does not show this user the totals
    promo: PromoSummary | None = None  # None: an older portal, or no promo data
    download_path: str


class PayoutRules(_Model):
    default_rate_pct: float
    product_rates: list[dict[str, Any]] = Field(default_factory=list)
    excluded_categories: list[str] = Field(default_factory=list)


class PayoutSummary(_Model):
    lines: int
    products: int
    excluded_lines: int
    excluded_products: list[str] = Field(default_factory=list)


class PayoutTotals(_Model):
    sold: float
    excluded: float
    commissionable: float
    commission: float


class CategoryTotal(_Model):
    category: str
    excluded: bool
    products: int
    sold: float | None = None


class RateGroup(_Model):
    rate_pct: float
    products: int
    sold: float | None = None
    commission: float | None = None


class RateOverride(_Model):
    match: str
    rate_pct: float
    products: list[str] = Field(default_factory=list)
    excluded_products: list[str] = Field(default_factory=list)


class RulesSource(_Model):
    type: Literal["saved", "one_off"]
    version: int | None = None
    saved_by: int | None = None
    saved_at: str | None = None


class SavedRates(_Model):
    """A saved commission rule set as the portal returns it. version is None when nothing is saved yet."""

    version: int | None = None
    default_rate_pct: float | None = None
    product_rates: list[dict[str, Any]] = Field(default_factory=list)
    saved_by: int | None = None
    saved_at: str | None = None
    note: str | None = None


class CommissionRules(SavedRates):
    reseller: Reseller
    always_excluded: list[str] = Field(default_factory=list)


class RuleProposal(_Model):
    """Rules recorded in the portal and waiting for an administrator to approve them there. Nothing is saved yet."""

    proposal_id: int
    approve_url: str
    expires_at: str


class CommissionPayout(_Model):
    """Commission worked out by the portal from the Reseller Commission Report. The lines stay in the Excel file."""

    reseller: Reseller
    from_date: date = Field(validation_alias="from")
    to_date: date = Field(validation_alias="to")
    rules: PayoutRules
    rules_source: RulesSource
    summary: PayoutSummary
    totals: PayoutTotals | None = None  # None: the portal does not show this user the totals
    by_category: list[CategoryTotal] = Field(default_factory=list)
    rate_groups: list[RateGroup] = Field(default_factory=list)
    overrides: list[RateOverride] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    download_path: str


# A large reseller takes the portal two queries per physician, so a report is given longer than other calls.
REPORT_TIMEOUT_SECONDS = 120.0


# ---- settings


ENVIRONMENTS = ("development", "staging", "production")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class PortalSettings(BaseModel):
    base_url: str
    environment: Literal["development", "staging", "production"]
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    verify: bool | str = True  # True, False, or the path of a CA bundle

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "PortalSettings":
        """One server process talks to one portal. Run one process per environment.

        PORTAL_ENV and PORTAL_BASE_URL are both required, so a missing variable can never fall back to another
        environment. Production must use https with certificate checking on.
        """
        env = os.environ if env is None else env
        environment = env.get("PORTAL_ENV", "").strip().lower()
        if environment not in ENVIRONMENTS:
            raise ValueError(f"Set PORTAL_ENV to one of: {', '.join(ENVIRONMENTS)}")
        base_url = env.get("PORTAL_BASE_URL", "").strip().rstrip("/")
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("Set PORTAL_BASE_URL to the portal address, for example https://portal.example.com")
        # The token and the bundle details cross this connection, so plain http is only for a portal on this machine.
        parsed = urlsplit(base_url)
        if parsed.scheme == "http" and parsed.hostname not in LOCAL_HOSTS:
            raise ValueError("PORTAL_BASE_URL must use https unless the portal runs on this machine.")

        verify: bool | str = True
        if env.get("PORTAL_VERIFY_TLS", "true").strip().lower() in {"0", "false", "no"}:
            if environment == "production":
                raise ValueError("PORTAL_VERIFY_TLS=false is not allowed for production.")
            verify = False
        elif env.get("PORTAL_CA_BUNDLE", "").strip():
            verify = env["PORTAL_CA_BUNDLE"].strip()
        timeout = float(env.get("PORTAL_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
        return cls(base_url=base_url, environment=environment, timeout_seconds=timeout, verify=verify)


def validation_from_refusal(error: PortalError) -> "ValidationResult | None":
    """What a refused create says about the bundle, as a validation result; None for any other kind of error.

    validation_changed: the bundle is still valid but is not what was approved (current summary and hash attached).
    validation_failed: it no longer passes (the errors attached). Either way nothing was created.
    """
    details = error.details
    if error.code == "validation_changed" and isinstance(details.get("summary"), dict) and isinstance(details.get("validation_hash"), str):
        return ValidationResult(
            valid=True, validation_hash=details["validation_hash"], warnings=details.get("warnings", []), summary=details["summary"]
        )
    if error.code == "validation_failed":
        return ValidationResult(valid=False, errors=details.get("errors", []), warnings=details.get("warnings", []))
    return None


# A current portal reports these for every bundle it would save. An older one accepts the same request but saves it as
# 503A with no state blocked, which is not what the user is told.
RULE_FIELDS = ("compounding_type", "restricted_states")


def require_current_rules(result: ValidationResult) -> ValidationResult:
    """The same result, or a refusal when a portal that does not apply these rules called the bundle valid."""
    if not result.valid or all(field in (result.summary or {}) for field in RULE_FIELDS):
        return result
    error = {
        "field": "portal",
        "code": "portal_out_of_date",
        "message": "This portal has not been updated for the 503A/503B and California rules, so the bundle cannot be "
        "created. Editing the draft will not help: the portal has to be updated.",
    }
    return result.model_copy(update={"valid": False, "validation_hash": None, "errors": [*result.errors, error]})


def idempotency_key(validation_hash: str) -> str:
    """The Idempotency-Key for a create: the same approved validation always gives the same key (64 hex characters)."""
    return hashlib.sha256(validation_hash.encode("ascii")).hexdigest()


# ---- client


class PortalClient:
    def __init__(self, settings: PortalSettings, *, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        # Pass an httpx client with a mock transport in tests.
        self._http = http or httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            verify=settings.verify,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- auth (login and logout are for the command-line helper, never for a model tool)

    async def login(self, username: str, password: str) -> LoginResult:
        data = await self._request("POST", "/mcp/auth/login", None, json={"username": username, "password": password})
        return LoginResult.model_validate(data)

    async def exchange(self, iris_pass: str) -> LoginResult:
        """A short portal session for the account linked to the person an IRIS-signed pass names."""
        try:
            data = await self._request("POST", "/mcp/auth/exchange", None, json={"pass": iris_pass})
            return LoginResult.model_validate(data)
        except ValueError:  # never repeat the answer: it may hold a token
            raise PortalUnavailable("bad_response", "The portal did not answer with a session.") from None

    async def logout(self, token: str) -> None:
        await self._request("POST", "/mcp/auth/logout", token)

    # -- reads

    async def product_options(self, token: str) -> ProductOptions:
        return ProductOptions.model_validate(await self._request("GET", "/mcp/product-options", token))

    async def search_products(
        self,
        token: str,
        *,
        q: str | None = None,
        location_id: int | None = None,
        category_id: int | None = None,
        include_inactive: bool = False,
        limit: int = 25,
        offset: int = 0,
    ) -> ProductPage:
        params = _params(
            q=q, location_id=location_id, category_id=category_id,
            include_inactive="1" if include_inactive else None, limit=limit, offset=offset,
        )
        return ProductPage.model_validate(await self._request("GET", "/mcp/products", token, params=params))

    async def get_product(self, token: str, product_id: int) -> PortalProduct | None:
        """One catalog product by id, active or not. None when the portal has no catalog product with this id.

        Kits, bundles and generated parts are not in the catalog, so they come back as None too.
        """
        if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id < 1:
            raise PortalError("invalid_input", "product_id must be a positive whole number")
        try:
            body = await self._request("GET", f"/mcp/products/{product_id}", token)
        except PortalError as error:
            if error.status == 404 and error.code == "not_found":
                return None
            raise
        try:
            return PortalProduct.model_validate(body)
        except ValidationError as error:
            # A portal without this endpoint answers /mcp/products/<id> with the product list.
            raise PortalUnavailable(
                "bad_response", "The portal did not answer with a product. It may not support GET /mcp/products/{id} yet.", status=200
            ) from error

    async def list_bundles(
        self,
        token: str,
        *,
        q: str | None = None,
        status: Literal["all", "active", "inactive"] = "all",
        created_from: date | None = None,
        created_to: date | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> BundlePage:
        """Bundles, newest first. created_from and created_to are inclusive dates in the portal's time zone."""
        params = _params(
            q=q, status=status, limit=limit, offset=offset,
            created_from=created_from.isoformat() if created_from else None,
            created_to=created_to.isoformat() if created_to else None,
        )
        page = BundlePage.model_validate(await self._request("GET", "/mcp/bundles", token, params=params))
        if created_from or created_to:
            _check_created_dates(page, created_from, created_to)
        return page

    async def get_bundle(self, token: str, product_id: int) -> dict[str, Any]:
        if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id < 1:
            raise PortalError("invalid_input", "product_id must be a positive whole number")
        return await self._request("GET", f"/mcp/bundles/{product_id}", token)

    # -- reports (the portal reads these from its report replica)

    async def list_resellers(self, token: str, *, q: str | None = None) -> ResellerList:
        """Every active reseller this user may run a report for. Not paged."""
        return ResellerList.model_validate(await self._request("GET", "/mcp/resellers", token, params=_params(q=q)))

    async def commission_report(self, token: str, reseller_id: int, from_date: date, to_date: date) -> CommissionReport:
        params = {"reseller_id": reseller_id, "from": from_date.isoformat(), "to": to_date.isoformat()}
        data = await self._request(
            "GET", "/mcp/reports/reseller-commission", token, params=params, timeout=REPORT_TIMEOUT_SECONDS
        )
        report = CommissionReport.model_validate(data)
        # The path is appended to the portal address and shown to the user, so it must stay on that portal.
        if not report.download_path.startswith("/reports/"):
            raise PortalUnavailable("bad_response", "The portal did not give a report download path.", status=200)
        return report

    async def commission_rules(self, token: str, reseller_id: int) -> CommissionRules:
        data = await self._request("GET", "/mcp/reports/commission-rules", token, params={"reseller_id": reseller_id})
        return CommissionRules.model_validate(data)

    async def propose_commission_rules(
        self,
        token: str,
        reseller_id: int,
        expected_version: int,
        default_rate_pct: str,
        product_rates: list[dict[str, Any]],
        note: str | None,
    ) -> RuleProposal:
        """Record rules for an administrator to approve in the portal. Saves nothing. Raises PortalError rules_changed
        (details: the current rules) if the saved version is no longer expected_version."""
        body: dict[str, Any] = {
            "reseller_id": reseller_id,
            "expected_version": expected_version,
            "default_rate_pct": default_rate_pct,
            "product_rates": product_rates,
        }
        if note:
            body["note"] = note
        proposal = RuleProposal.model_validate(
            await self._request("POST", "/mcp/reports/commission-rules/proposals", token, json=body)
        )
        # As with report downloads, the path is shown to the user, so it must stay on that portal.
        if not proposal.approve_url.startswith("/reports/"):
            raise PortalUnavailable("bad_response", "The portal did not give an approval page path.", status=201)
        return proposal

    async def commission_payout(
        self,
        token: str,
        reseller_id: int,
        from_date: date,
        to_date: date,
        *,
        rules_version: int | None = None,
        default_rate_pct: str | None = None,
        product_rates: list[dict[str, Any]] | None = None,
        extra_excluded_categories: list[str] | None = None,
    ) -> CommissionPayout:
        """The portal works the commission out, from saved rules (rules_version) or from rates for this run only.

        Rates travel as text and JSON; the portal checks every one. A stale rules_version is PortalError
        rules_changed (details: the current rules).
        """
        params: dict[str, Any] = {"reseller_id": reseller_id, "from": from_date.isoformat(), "to": to_date.isoformat()}
        if rules_version is not None:
            params["rules_version"] = rules_version
        if default_rate_pct is not None:
            params["default_rate_pct"] = default_rate_pct
        if product_rates:
            params["product_rates"] = json.dumps(product_rates, separators=(",", ":"))
        if extra_excluded_categories:
            params["extra_excluded_categories"] = json.dumps(extra_excluded_categories, separators=(",", ":"))
        data = await self._request(
            "GET", "/mcp/reports/reseller-commission-payout", token, params=params, timeout=REPORT_TIMEOUT_SECONDS
        )
        payout = CommissionPayout.model_validate(data)
        if not payout.download_path.startswith("/reports/"):
            raise PortalUnavailable("bad_response", "The portal did not give a report download path.", status=200)
        return payout

    def page_url(self, path: str) -> str:
        """The address of a portal page, for the user to open in their browser."""
        return self._settings.base_url + path

    # -- bundles

    async def validate_bundle(self, token: str, bundle: dict[str, Any]) -> ValidationResult:
        """Dry run. Writes nothing. A bundle that fails the rules comes back with valid=False, not as an error."""
        return ValidationResult.model_validate(await self._request("POST", "/mcp/bundles/validate", token, json=bundle))

    async def create_bundle(self, token: str, bundle: dict[str, Any], validation_hash: str) -> CreatedBundle:
        """Create the bundle that was validated and approved. Sending the same request again returns the same bundle.

        Raises PortalError with code validation_changed (details: the current summary and hash) when the bundle or
        the catalog changed since validation, and validation_failed (details: the errors) when it no longer passes.
        """
        payload = {**bundle, "validation_hash": validation_hash}
        data = await self._request(
            "POST", "/mcp/bundles", token, json=payload, headers={"Idempotency-Key": idempotency_key(validation_hash)}
        )
        return CreatedBundle.model_validate(data)

    # -- plumbing

    async def _request(
        self,
        method: str,
        path: str,
        token: str | None,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        request_headers = {"Accept": "application/json", **(headers or {})}
        if token is not None:
            if not TOKEN_PATTERN.fullmatch(token):
                raise PortalAuthError("invalid_credentials", "The portal token is missing or malformed. Log in again.")
            request_headers["Authorization"] = f"Bearer {token}"

        try:
            response = await self._http.request(
                method, path, params=params, json=json, headers=request_headers,
                timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
            )
        except httpx.HTTPError as error:
            # The error text names the host or the failure, never the request headers.
            raise PortalUnavailable("portal_unreachable", f"Could not reach the portal ({type(error).__name__}).") from error
        return _read(response)


def _check_created_dates(page: BundlePage, created_from: date | None, created_to: date | None) -> None:
    """A portal that does not know the date filter ignores it and returns every bundle. Refuse that answer
    rather than show bundles from outside the range the user asked for."""
    for item in page.items:
        day = item.created_at.date() if item.created_at else None
        if day is None or (created_from and day < created_from) or (created_to and day > created_to):
            raise PortalUnavailable(
                "bad_response",
                "The portal did not filter bundles by created date. It may not support created_from and "
                "created_to on GET /mcp/bundles yet.",
                status=200,
            )


def _params(**values: Any) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None and value != ""}


def _read(response: httpx.Response) -> Any:
    """The decoded JSON body of a success, or a PortalError for anything else."""
    status = response.status_code
    if status == 204:
        return None
    try:
        body = response.json()
    except ValueError:
        body = None

    if 200 <= status < 300:
        if isinstance(body, dict):
            return body
        raise PortalUnavailable("bad_response", "The portal answered with something that is not JSON.", status=status)

    code, message, details = _error_parts(body, status)
    if status == 401:
        raise PortalAuthError(code, message, status=status, details=details)
    if body is None or not isinstance(body, dict):
        # An HTML error page from a gateway, for example.
        raise PortalUnavailable("bad_response", f"The portal answered HTTP {status} without a JSON body.", status=status)
    raise PortalError(code, message, status=status, details=details)


def _error_parts(body: Any, status: int) -> tuple[str, str, dict[str, Any]]:
    # The portal's own format: {"error": {"code", "message", "details"?}}.
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        error = body["error"]
        details = error.get("details")
        return (
            str(error.get("code") or f"http_{status}"),
            str(error.get("message") or f"The portal answered HTTP {status}."),
            details if isinstance(details, dict) else {},
        )
    # The framework's generic format, for example {"status": false, "message": "Unknown method"}.
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return f"http_{status}", body["message"], {}
    return f"http_{status}", f"The portal answered HTTP {status}.", {}
