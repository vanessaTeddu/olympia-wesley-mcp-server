import asyncio
import json
import re
from datetime import date
from pathlib import Path

import httpx
import pytest

from portal.client import (
    PortalAuthError,
    PortalClient,
    PortalError,
    PortalSettings,
    PortalUnavailable,
    idempotency_key,
)

TOKEN = "a1" * 32
HASH = "48e463b0eab85cf9a9b87316ac8d21876d2c707d8cde1cb071c429d0292704c3"
FIXTURES = Path(__file__).parent / "fixtures"
BUNDLE = {
    "title": "ZZ TEST create", "category": 15, "compounding_type": "503A", "sell": 100, "cost": 20, "minimum": 70,
    "components": [{"product_id": 1661, "quantity": 2}, {"product_id": 1127, "quantity": 1}],
}


def make_client(handler):
    """A client whose HTTP calls go to `handler(request) -> httpx.Response`. Returns (client, seen_requests)."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(base_url="https://portal.test", transport=httpx.MockTransport(record))
    return PortalClient(PortalSettings(base_url="https://portal.test", environment="development"), http=http), seen


def run(coro):
    return asyncio.run(coro)


def json_response(status: int, body) -> httpx.Response:
    return httpx.Response(status, json=body)


def test_search_products_sends_token_and_filters():
    page = {
        "items": [{
            "product_id": 1661, "name": "Alpha - Lipoic Acid 25mg/ml", "label_name": "x", "location_id": 1,
            "dispense_size": "30ml", "concentration": "25mg/ml", "category_id": 3, "active": True,
            "visibility": "prescriptions", "controlled": 0, "cold_ship": True, "kit_component_only": False, "sell": "9.00",
            "something_new": 1,
        }],
        "total": 1, "limit": 20, "offset": 0,
    }
    client, seen = make_client(lambda request: json_response(200, page))
    result = run(client.search_products(TOKEN, q="alpha", location_id=1, limit=20))
    request = seen[0]
    assert request.url.path == "/mcp/products"
    assert dict(request.url.params) == {"q": "alpha", "location_id": "1", "limit": "20", "offset": "0"}
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert result.items[0].cold_ship is True and result.total == 1


PRODUCT = {
    "product_id": 1661, "name": "Alpha - Lipoic Acid 25mg/ml", "label_name": "x", "location_id": 1, "dispense_size": "30ml",
    "concentration": "25mg/ml", "category_id": 3, "active": False, "visibility": "prescriptions", "controlled": 0,
    "cold_ship": True, "kit_component_only": False, "sell": "9.00",
}


def test_get_product_reads_one_product_by_id():
    client, seen = make_client(lambda request: json_response(200, PRODUCT))
    product = run(client.get_product(TOKEN, 1661))
    assert seen[0].method == "GET" and seen[0].url.path == "/mcp/products/1661" and not seen[0].url.params
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert product.product_id == 1661 and product.active is False and product.cold_ship is True


def test_get_product_returns_none_when_the_portal_has_no_such_catalog_product():
    client, _ = make_client(lambda request: json_response(404, {"error": {"code": "not_found", "message": "Product not found"}}))
    assert run(client.get_product(TOKEN, 5)) is None


@pytest.mark.parametrize("status,body,error_type,code", [
    (400, {"error": {"code": "invalid_input", "message": "m"}}, PortalError, "invalid_input"),
    (401, {"error": {"code": "invalid_credentials", "message": "m"}}, PortalAuthError, "invalid_credentials"),
    (404, {"status": False, "message": "Unknown method"}, PortalError, "http_404"),
    (500, {"error": {"code": "boom", "message": "m"}}, PortalError, "boom"),
])
def test_get_product_other_errors_are_not_hidden_as_not_found(status, body, error_type, code):
    client, _ = make_client(lambda request: json_response(status, body))
    with pytest.raises(error_type) as raised:
        run(client.get_product(TOKEN, 5))
    assert raised.value.code == code and not isinstance(raised.value, PortalUnavailable)


def test_get_product_against_a_portal_without_the_endpoint_is_an_error_not_a_product():
    # An older portal routes /mcp/products/5 to the product list.
    client, _ = make_client(lambda request: json_response(200, {"items": [], "total": 0, "limit": 25, "offset": 0}))
    with pytest.raises(PortalUnavailable) as raised:
        run(client.get_product(TOKEN, 5))
    assert raised.value.code == "bad_response"


def test_get_product_rejects_bad_ids_without_calling_the_portal():
    client, seen = make_client(lambda request: json_response(200, PRODUCT))
    for bad in (0, -1, True, "5", "null", None, 1.5):
        with pytest.raises(PortalError):
            run(client.get_product(TOKEN, bad))
    assert seen == []


def test_include_inactive_is_sent_as_1():
    client, seen = make_client(lambda request: json_response(200, {"items": [], "total": 0, "limit": 25, "offset": 0}))
    run(client.search_products(TOKEN, include_inactive=True))
    assert seen[0].url.params["include_inactive"] == "1"


def test_validate_returns_hash_and_warnings_for_a_valid_bundle():
    body = {
        "valid": True, "errors": [], "duplicates": [], "validation_hash": HASH,
        "warnings": [{"field": "vial_count", "code": "vial_count_not_set", "message": "m"}],
        "summary": {"name": "ZZ TEST create", "vial_count": 1, "cold_ship": 1},
    }
    client, seen = make_client(lambda request: json_response(200, body))
    result = run(client.validate_bundle(TOKEN, BUNDLE))
    assert result.valid and result.validation_hash == HASH and len(result.validation_hash) == 64
    assert result.warnings[0]["code"] == "vial_count_not_set" and result.summary["vial_count"] == 1
    assert json.loads(seen[0].content) == BUNDLE and seen[0].url.path == "/mcp/bundles/validate"


def test_validate_reports_an_invalid_bundle_as_a_result_not_an_error():
    body = {"valid": False, "errors": [{"field": "category", "code": "invalid", "message": "bad"}],
            "warnings": [], "duplicates": [], "summary": None, "validation_hash": None}
    client, _ = make_client(lambda request: json_response(200, body))
    result = run(client.validate_bundle(TOKEN, BUNDLE))
    assert result.valid is False and result.validation_hash is None and result.errors[0]["field"] == "category"


def test_create_sends_hash_in_body_and_idempotency_key_header():
    fixture = json.loads((FIXTURES / "portal_create_201.json").read_text())
    client, seen = make_client(lambda request: json_response(201, fixture))
    result = run(client.create_bundle(TOKEN, BUNDLE, HASH))
    request = seen[0]
    assert request.method == "POST" and request.url.path == "/mcp/bundles"
    assert json.loads(request.content) == {**BUNDLE, "validation_hash": HASH}
    key = request.headers["Idempotency-Key"]
    assert key == idempotency_key(HASH) and re.fullmatch(r"[A-Za-z0-9_-]{16,64}", key)
    assert result.created and not result.replayed and result.bundle["product_id"] == 1929
    assert result.bundle["active"] is False and len(result.warnings) == 2


def test_create_replay_is_marked_replayed():
    fixture = json.loads((FIXTURES / "portal_create_201.json").read_text()) | {"replayed": True}
    client, _ = make_client(lambda request: json_response(200, fixture))
    assert run(client.create_bundle(TOKEN, BUNDLE, HASH)).replayed is True


def test_idempotency_key_is_stable_and_differs_per_hash():
    assert idempotency_key(HASH) == idempotency_key(HASH)
    assert idempotency_key(HASH) != idempotency_key("b" * 64)


def test_validation_changed_carries_the_current_summary_and_hash():
    body = {"error": {"code": "validation_changed", "message": "re-approve", "details": {
        "validation_hash": "f" * 64, "warnings": [], "summary": {"name": "x"}}}}
    client, _ = make_client(lambda request: json_response(409, body))
    with pytest.raises(PortalError) as raised:
        run(client.create_bundle(TOKEN, BUNDLE, HASH))
    assert raised.value.code == "validation_changed" and raised.value.status == 409
    assert raised.value.details["validation_hash"] == "f" * 64


def test_validation_failed_carries_the_errors():
    body = {"error": {"code": "validation_failed", "message": "no", "details": {
        "errors": [{"field": "category", "code": "invalid", "message": "bad"}], "warnings": []}}}
    client, _ = make_client(lambda request: json_response(422, body))
    with pytest.raises(PortalError) as raised:
        run(client.create_bundle(TOKEN, BUNDLE, HASH))
    assert raised.value.code == "validation_failed" and raised.value.details["errors"][0]["field"] == "category"


@pytest.mark.parametrize("status,code", [(429, "rate_limited"), (503, "busy"), (500, "create_failed"), (413, "body_too_large")])
def test_other_portal_errors_keep_their_code(status, code):
    client, _ = make_client(lambda request: json_response(status, {"error": {"code": code, "message": "m"}}))
    with pytest.raises(PortalError) as raised:
        run(client.create_bundle(TOKEN, BUNDLE, HASH))
    assert raised.value.code == code and raised.value.status == status
    assert not isinstance(raised.value, (PortalAuthError, PortalUnavailable))


def test_401_is_an_auth_error():
    client, _ = make_client(lambda request: json_response(401, {"error": {"code": "invalid_credentials", "message": "Invalid or expired token"}}))
    with pytest.raises(PortalAuthError) as raised:
        run(client.product_options(TOKEN))
    assert raised.value.status == 401


def test_framework_error_format_is_understood():
    client, _ = make_client(lambda request: json_response(404, {"status": False, "message": "Unknown method"}))
    with pytest.raises(PortalError) as raised:
        run(client.get_bundle(TOKEN, 5))
    assert raised.value.code == "http_404" and raised.value.message == "Unknown method"


def test_html_error_page_is_unavailable():
    client, _ = make_client(lambda request: httpx.Response(502, text="<html>Bad gateway</html>"))
    with pytest.raises(PortalUnavailable) as raised:
        run(client.product_options(TOKEN))
    assert raised.value.code == "bad_response" and raised.value.status == 502


def test_success_that_is_not_json_is_unavailable():
    client, _ = make_client(lambda request: httpx.Response(200, text="<html>login</html>"))
    with pytest.raises(PortalUnavailable):
        run(client.product_options(TOKEN))


def test_timeout_and_connection_failure_are_unavailable():
    def boom(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    client, _ = make_client(boom)
    with pytest.raises(PortalUnavailable) as raised:
        run(client.product_options(TOKEN))
    assert raised.value.code == "portal_unreachable"


@pytest.mark.parametrize("token", ["", "short", "G" * 64, TOKEN + "0", f"{TOKEN}\r\nX-Evil: 1"])
def test_malformed_token_is_rejected_before_any_request(token):
    client, seen = make_client(lambda request: json_response(200, {}))
    with pytest.raises(PortalAuthError):
        run(client.product_options(token))
    assert seen == []


def test_token_never_appears_in_error_text():
    client, _ = make_client(lambda request: json_response(401, {"error": {"code": "invalid_credentials", "message": "Invalid or expired token"}}))
    with pytest.raises(PortalAuthError) as raised:
        run(client.list_bundles(TOKEN))
    assert TOKEN not in str(raised.value) and TOKEN not in repr(raised.value.details)


def test_get_bundle_rejects_non_numeric_ids_without_calling_the_portal():
    client, seen = make_client(lambda request: json_response(200, {}))
    for bad in (0, -1, True, "null", None):
        with pytest.raises(PortalError):
            run(client.get_bundle(TOKEN, bad))
    assert seen == []


def test_list_bundles_passes_status_and_search():
    client, seen = make_client(lambda request: json_response(200, {"items": [{
        "product_id": 1929, "name": "n", "active": False, "orderable": True, "component_count": 2}], "total": 1, "limit": 25, "offset": 0}))
    page = run(client.list_bundles(TOKEN, q="zz", status="inactive"))
    assert dict(seen[0].url.params)["status"] == "inactive" and seen[0].url.params["q"] == "zz"
    assert page.items[0].component_count == 2


def test_list_bundles_sends_created_dates_and_reads_created_at():
    # Ready for when the portal supports date filters; the MCP tool does not offer them yet.
    client, seen = make_client(lambda request: json_response(200, {"items": [{
        "product_id": 1929, "name": "n", "active": False, "created_at": "2026-11-15 16:20:00"}], "total": 1, "limit": 25, "offset": 0}))
    page = run(client.list_bundles(TOKEN, created_from=date(2026, 11, 1), created_to=date(2026, 11, 30)))
    assert seen[0].url.params["created_from"] == "2026-11-01" and seen[0].url.params["created_to"] == "2026-11-30"
    assert page.items[0].created_at.date() == date(2026, 11, 15)


@pytest.mark.parametrize("item", [
    {"product_id": 1, "name": "n", "active": False},  # a portal that ignored the filter and sends no dates
    {"product_id": 1, "name": "n", "active": False, "created_at": "2026-10-31 23:59:59"},  # outside the range
])
def test_list_bundles_refuses_results_outside_the_requested_dates(item):
    client, _ = make_client(lambda request: json_response(200, {"items": [item], "total": 1, "limit": 25, "offset": 0}))
    with pytest.raises(PortalUnavailable, match="did not filter bundles by created date"):
        run(client.list_bundles(TOKEN, created_from=date(2026, 11, 1)))


def test_login_returns_a_token_and_needs_no_bearer_header():
    body = {"access_token": TOKEN, "expires_in": 28800, "user": {"id": 7, "username": "tester"}}
    client, seen = make_client(lambda request: json_response(200, body))
    result = run(client.login("tester", "pw"))
    assert result.access_token == TOKEN and "Authorization" not in seen[0].headers


def test_login_lockout_is_a_portal_error():
    client, _ = make_client(lambda request: json_response(423, {"error": {"code": "account_locked", "message": "Too many attempts."}}))
    with pytest.raises(PortalError) as raised:
        run(client.login("tester", "pw"))
    assert raised.value.code == "account_locked" and raised.value.status == 423


def test_logout_accepts_204():
    client, seen = make_client(lambda request: httpx.Response(204))
    assert run(client.logout(TOKEN)) is None and seen[0].url.path == "/mcp/auth/logout"


def env(**extra):
    return {"PORTAL_ENV": "development", "PORTAL_BASE_URL": "https://p.example.com/", **extra}


def test_settings_from_env():
    settings = PortalSettings.from_env(env(PORTAL_VERIFY_TLS="false"))
    assert settings.base_url == "https://p.example.com" and settings.verify is False and settings.environment == "development"
    assert PortalSettings.from_env(env(PORTAL_CA_BUNDLE="/ca.pem")).verify == "/ca.pem"
    assert PortalSettings.from_env(env()).verify is True


@pytest.mark.parametrize("name", ["development", "staging", "production", " Production "])
def test_each_environment_is_accepted(name):
    assert PortalSettings.from_env(env(PORTAL_ENV=name)).environment == name.strip().lower()


@pytest.mark.parametrize("bad", [{}, {"PORTAL_ENV": ""}, {"PORTAL_ENV": "prod"}, {"PORTAL_ENV": "test"}])
def test_environment_is_required_and_must_be_known(bad):
    with pytest.raises(ValueError, match="PORTAL_ENV"):
        PortalSettings.from_env({"PORTAL_BASE_URL": "https://p", **bad})


def test_base_url_is_required_and_must_be_a_url():
    with pytest.raises(ValueError, match="PORTAL_BASE_URL"):
        PortalSettings.from_env({"PORTAL_ENV": "staging"})
    with pytest.raises(ValueError, match="PORTAL_BASE_URL"):
        PortalSettings.from_env(env(PORTAL_BASE_URL="portal.example.com"))


def test_production_cannot_turn_off_certificate_checks():
    with pytest.raises(ValueError, match="production"):
        PortalSettings.from_env(env(PORTAL_ENV="production", PORTAL_VERIFY_TLS="false"))
    assert PortalSettings.from_env(env(PORTAL_ENV="staging", PORTAL_VERIFY_TLS="false")).verify is False


def test_plain_http_only_for_a_portal_on_this_machine():
    assert PortalSettings.from_env(env(PORTAL_BASE_URL="http://localhost:8080")).base_url == "http://localhost:8080"
    assert PortalSettings.from_env(env(PORTAL_BASE_URL="http://127.0.0.1")).environment == "development"
    for url in ("http://vt.olympia-development.com", "http://localhost.evil.com"):
        with pytest.raises(ValueError, match="https"):
            PortalSettings.from_env(env(PORTAL_BASE_URL=url))
