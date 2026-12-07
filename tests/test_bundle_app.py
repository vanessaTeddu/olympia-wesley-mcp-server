import hashlib
import json
from contextlib import contextmanager

import httpx
import pytest
from starlette.testclient import TestClient

from bundle_app.api import MAX_BODY_BYTES, create_app
from bundle_app.config import AppSettings
from bundle_app.sessions import MAX_REVIEWS_PER_SESSION, RateLimiter, SessionStore
from bundles.draft import BundleSpec
from fake_portal import TOKEN, FakePortal
from portal.client import PortalClient, PortalSettings

SPEC = {
    "title": "ZZ TEST app kit", "category_id": 15, "compounding_type": "503A", "sell": 100, "cost": 20, "minimum": 70,
    "components": [{"product_id": 1661, "quantity": 2}, {"product_id": 1127, "quantity": 1}],
}
ORIGIN = "https://testserver"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class Harness:
    def __init__(self, client: TestClient, portal: FakePortal, clock: Clock) -> None:
        self.client, self.portal, self.clock = client, portal, clock
        self.csrf = ""

    def login(self, username="tester", password="pw") -> httpx.Response:
        response = self.client.post("/api/login", json={"username": username, "password": password})
        if response.status_code == 200:
            self.csrf = response.json()["csrf_token"]
        return response

    def post(self, path, body, csrf=None, **kwargs):
        headers = {"X-CSRF-Token": self.csrf if csrf is None else csrf, **kwargs.pop("headers", {})}
        return self.client.post(path, json=body, headers=headers, **kwargs)

    def validate(self, spec=SPEC) -> httpx.Response:
        return self.post("/api/bundles/validate", spec)

    def confirm(self, review_id) -> httpx.Response:
        return self.post("/api/bundles", {"review_id": review_id})

    def creates(self):
        return [r for r in self.portal.requests if r.method == "POST" and r.url.path == "/mcp/bundles"]


@contextmanager
def make_app(environment="development", **settings):
    portal, clock = FakePortal(), Clock()
    portal_settings = PortalSettings(base_url="https://portal.test", environment=environment)
    http = httpx.AsyncClient(base_url="https://portal.test", transport=portal.transport())
    app_settings = AppSettings(portal=portal_settings, **settings)
    app = create_app(PortalClient(portal_settings, http=http), app_settings, clock)
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
        yield Harness(client, portal, clock)


@pytest.fixture
def h():
    with make_app() as harness:
        yield harness


@pytest.fixture
def user(h):
    assert h.login().status_code == 200
    return h


# ---- session and login


def test_session_before_login_shows_only_the_environment():
    with make_app("staging") as h:
        assert h.client.get("/api/session").json() == {
            "authenticated": False, "environment": "staging", "user": None, "csrf_token": None, "expires_at": None}


def test_login_sets_a_secure_cookie_and_never_exposes_the_portal_token(h):
    response = h.login()
    body = response.json()
    assert response.status_code == 200 and body["authenticated"] and body["user"] == {"id": 7, "username": "tester"}
    assert body["csrf_token"] and body["environment"] == "development"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    assert TOKEN not in response.text and TOKEN not in cookie
    assert h.portal.logins == [{"username": "tester", "password": "pw"}]
    assert h.client.get("/api/session").json()["user"]["username"] == "tester"


def test_wrong_password_is_a_401_without_a_session(h):
    response = h.login(password="nope")
    assert response.status_code == 401 and response.json()["error"]["code"] == "invalid_credentials"
    assert "set-cookie" not in response.headers
    assert h.client.get("/api/session").json()["authenticated"] is False


def test_locked_account_is_reported(h):
    response = h.login("locked", "x")
    assert response.status_code == 423 and response.json()["error"]["code"] == "account_locked"


def test_invalid_login_input_never_echoes_the_password(h):
    secret = "Sup3r-secret-pw"
    # The password itself is the invalid field here (a list, not text), so a validation message could echo it.
    for body in ({"username": "tester", "password": [secret]}, {"username": "tester", "password": {"x": secret}},
                 {"username": "tester", "password": secret * 100}):
        response = h.client.post("/api/login", json=body)
        assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_input"
        assert secret not in response.text
    assert h.client.post("/api/login", json={"username": "tester", "password": secret, "extra": 1}).status_code == 422
    assert h.client.post("/api/login", json={"username": "", "password": secret}).status_code == 422
    assert h.portal.logins == []


def test_login_attempts_are_limited_before_they_reach_the_portal(h):
    codes = [h.login(password="nope").status_code for _ in range(21)]
    assert codes[:20] == [401] * 20 and codes[20] == 429
    assert len(h.portal.logins) == 20
    assert h.login().status_code == 429  # a correct password is refused too while limited
    h.clock.now += 601
    assert h.login().status_code == 200


def test_logging_in_again_replaces_the_session_id(h):
    first = h.login().cookies["bundle_session"]
    second = h.login().cookies["bundle_session"]
    assert first != second
    h.client.cookies.clear()
    h.client.cookies.set("bundle_session", first)
    assert h.client.get("/api/options").status_code == 401  # the old id is dead


@pytest.mark.parametrize("method,path", [
    ("get", "/api/options"), ("get", "/api/products"), ("get", "/api/bundles"), ("get", "/api/bundles/5"),
    ("post", "/api/bundles/validate"), ("post", "/api/bundles"), ("post", "/api/logout"),
])
def test_everything_but_login_and_session_needs_a_login(h, method, path):
    response = getattr(h.client, method)(path, **({"json": {}} if method == "post" else {}))
    assert response.status_code == 401 and response.json()["error"]["code"] == "not_logged_in"
    assert h.portal.requests == []


def test_logout_ends_both_sessions_and_clears_the_cookie(user):
    response = user.post("/api/logout", None)
    assert response.status_code == 204 and "bundle_session=" in response.headers["set-cookie"]
    assert TOKEN in user.portal.revoked
    assert user.client.get("/api/session").json()["authenticated"] is False
    assert user.client.get("/api/options").status_code == 401


def test_logout_still_works_when_the_portal_already_dropped_the_token(user):
    user.portal.revoked.add(TOKEN)
    assert user.post("/api/logout", None).status_code == 204
    assert user.client.get("/api/session").json()["authenticated"] is False


def test_a_token_the_portal_rejects_ends_the_session(user):
    user.portal.revoked.add(TOKEN)
    response = user.client.get("/api/options")
    assert response.status_code == 401 and response.json()["error"]["code"] == "session_expired"
    assert user.client.get("/api/session").json()["authenticated"] is False


def test_sessions_end_when_idle(user):
    user.clock.now += 3000
    assert user.client.get("/api/options").status_code == 200  # activity keeps it alive
    user.clock.now += 3000
    assert user.client.get("/api/options").status_code == 200
    user.clock.now += 3601
    assert user.client.get("/api/options").status_code == 401  # idle for over an hour
    assert user.client.get("/api/session").json()["authenticated"] is False


def test_sessions_end_at_the_portal_token_lifetime_even_when_active(user):
    for _ in range(8):  # 8 x 3500s = 28000s: still inside the 28800s (8 hour) token lifetime
        user.clock.now += 3500
        assert user.client.get("/api/options").status_code == 200
    user.clock.now += 3500
    assert user.client.get("/api/options").status_code == 401


# ---- csrf and origin


def test_changing_requests_need_the_csrf_token(user):
    assert user.post("/api/bundles/validate", SPEC, csrf="").status_code == 403
    response = user.post("/api/bundles/validate", SPEC, csrf="x" * 43)
    assert response.status_code == 403 and response.json()["error"]["code"] == "csrf_failed"
    assert user.post("/api/bundles/validate", SPEC).status_code == 200
    assert user.client.get("/api/options").status_code == 200  # reads do not need it


def test_requests_from_another_origin_are_refused(user):
    response = user.post("/api/bundles/validate", SPEC, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403 and response.json()["error"]["code"] == "forbidden_origin"
    assert user.post("/api/bundles/validate", SPEC, headers={"Origin": "null"}).status_code == 403
    assert user.post("/api/bundles/validate", SPEC, headers={"Origin": ORIGIN}).status_code == 200
    assert user.creates() == []


def test_login_checks_the_origin_too(h):
    response = h.client.post("/api/login", json={"username": "tester", "password": "pw"}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403 and h.portal.logins == []


def test_a_configured_origin_is_allowed():
    with make_app(allowed_origins=("https://bundles.example.com",)) as h:
        h.client.post("/api/login", json={"username": "tester", "password": "pw"}, headers={"Origin": "https://bundles.example.com"})
        assert h.client.get("/api/session").json()["authenticated"] is True


# ---- validate and confirm


def test_a_portal_without_the_new_rules_gets_no_review_to_confirm(user):
    user.portal.reports_rules = False
    body = user.validate().json()
    assert body["valid"] is False and body["review_id"] is None
    assert [e["code"] for e in body["errors"]] == ["portal_out_of_date"]


def test_validate_returns_a_review_and_keeps_the_hash_on_the_server(user):
    response = user.validate()
    body = response.json()
    assert response.status_code == 200 and body["valid"] and body["review_id"] and body["environment"] == "development"
    assert {w["code"] for w in body["warnings"]} == {"storage_instruction_missing", "state_restricted"}
    assert body["summary"]["name"] == "ZZ TEST app kit" and body["bundle"]["category_id"] == 15
    assert "validation_hash" not in response.text and TOKEN not in response.text
    assert user.portal.requests[-1].headers["Authorization"] == f"Bearer {TOKEN}"
    assert user.creates() == []  # validating writes nothing


def test_an_invalid_bundle_has_no_review_to_confirm(user):
    bad = {**SPEC, "components": [{"product_id": 9001, "quantity": 1}]}
    body = user.validate(bad).json()
    assert body["valid"] is False and body["review_id"] is None and body["summary"] is None
    assert body["errors"][0]["code"] == "controlled"


def test_confirm_creates_the_reviewed_bundle_once(user):
    review = user.validate().json()
    created = user.confirm(review["review_id"])
    body = created.json()
    assert created.status_code == 201 and body["product_id"] == 2000 and body["active"] is False
    assert body["replayed"] is False and body["environment"] == "development" and "inactive" in body["note"]

    request = user.creates()[0]
    sent = json.loads(request.content)
    assert sent["title"] == "ZZ TEST app kit" and sent["category"] == 15
    assert request.headers["Idempotency-Key"] == hashlib.sha256(sent["validation_hash"].encode()).hexdigest()
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"

    again = user.confirm(review["review_id"])
    assert again.status_code == 200 and again.json()["product_id"] == 2000 and again.json()["replayed"] is True
    assert len(user.portal.created) == 1 and len(user.creates()) == 1


def test_confirm_needs_a_review_the_user_was_shown(user):
    assert user.confirm("nonsense").json()["error"]["code"] == "review_not_found"
    assert user.confirm("nonsense").status_code == 404
    assert user.post("/api/bundles", {"review_id": "x", "validation_hash": "a" * 64}).status_code == 422
    assert user.post("/api/bundles", SPEC).status_code == 422  # a bundle cannot be created without a review
    assert user.creates() == []


def test_one_users_review_cannot_be_confirmed_by_another(user):
    review_id = user.validate().json()["review_id"]
    user.client.cookies.clear()
    assert user.login("other", "pw2").status_code == 200
    response = user.confirm(review_id)
    assert response.status_code == 404 and user.creates() == []


def test_a_bundle_changed_after_review_must_be_reviewed_again(user):
    review_id = user.validate().json()["review_id"]
    user.portal.sell_markup = 5
    response = user.confirm(review_id)
    error = response.json()["error"]
    assert response.status_code == 409 and error["code"] == "validation_changed" and user.portal.created == []
    refreshed = error["details"]["review"]
    assert refreshed["valid"] and refreshed["summary"]["sell"] == 105 and refreshed["review_id"] != review_id
    assert user.confirm(review_id).status_code == 404  # the old approval is gone
    assert user.confirm(refreshed["review_id"]).status_code == 201 and len(user.portal.created) == 1


def test_a_bundle_that_stops_validating_is_reported(user):
    review_id = user.validate().json()["review_id"]
    user.portal.catalog[1127]["active"] = False
    response = user.confirm(review_id)
    error = response.json()["error"]
    assert response.status_code == 422 and error["code"] == "validation_failed" and error["details"]["errors"]
    assert user.confirm(review_id).status_code == 404 and user.portal.created == []


def test_portal_refusals_keep_their_status_and_code(user):
    review_id = user.validate().json()["review_id"]
    user.portal.fail_next = (429, "rate_limited")
    response = user.confirm(review_id)
    assert response.status_code == 429 and response.json()["error"]["code"] == "rate_limited"
    assert user.confirm(review_id).status_code == 201  # the review survives a refusal that changed nothing


def test_invalid_bundle_shapes_are_rejected_before_the_portal(user):
    before = len(user.portal.requests)
    response = user.validate({**SPEC, "components": []})
    errors = response.json()["error"]["details"]["errors"]
    assert response.status_code == 422 and any(e["field"].startswith("components") for e in errors)
    assert user.validate({**SPEC, "unknown": 1}).status_code == 422
    assert len(user.portal.requests) == before


def test_oversize_bodies_are_refused(user):
    response = user.client.post("/api/bundles/validate", content=b'{"title":"' + b"x" * (MAX_BODY_BYTES + 10) + b'"}',
                                headers={"X-CSRF-Token": user.csrf, "Content-Type": "application/json"})
    assert response.status_code == 413 and response.json()["error"]["code"] == "body_too_large"
    assert user.creates() == []


# ---- reads


def test_lookups_pass_through_to_the_portal(user):
    assert {"id": 15, "name": "IV Kits"} in user.client.get("/api/options").json()["categories"]
    page = user.client.get("/api/products", params={"q": "alpha", "limit": 5}).json()
    assert [p["product_id"] for p in page["items"]] == [1661] and page["total"] == 1
    assert user.client.get("/api/bundles").json()["total"] == 0
    user.confirm(user.validate().json()["review_id"])
    assert user.client.get("/api/bundles").json()["items"][0]["product_id"] == 2000
    assert user.client.get("/api/bundles/2000").json()["name"] == "ZZ TEST app kit"
    assert user.client.get("/api/bundles/999").status_code == 404
    assert user.client.get("/api/bundles/0").status_code == 422
    assert user.client.get("/api/bundles/null").status_code == 422
    assert user.client.get("/api/products", params={"limit": 1000}).status_code == 422


# ---- errors and headers


def test_a_portal_outage_is_a_502(user):
    user.portal.down = True
    response = user.client.get("/api/options")
    assert response.status_code == 502 and response.json()["error"]["code"] == "portal_unreachable"
    assert user.client.get("/api/session").json()["authenticated"] is True  # an outage does not end the session


def test_unexpected_errors_are_generic(user, monkeypatch):
    async def boom(self, token):
        raise RuntimeError("secret internal detail " + token)

    monkeypatch.setattr(PortalClient, "product_options", boom)
    response = user.client.get("/api/options")
    assert response.status_code == 500 and response.json()["error"]["code"] == "internal_error"
    assert "secret" not in response.text and TOKEN not in response.text


def test_unknown_routes_and_methods_get_the_error_format(user):
    assert user.client.get("/api/nothing").json()["error"]["code"] == "not_found"
    assert user.client.put("/api/options").status_code == 405


def test_security_headers_and_environment(user):
    response = user.client.get("/api/session")
    assert response.headers["X-Content-Type-Options"] == "nosniff" and response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Cache-Control"] == "no-store" and response.headers["X-Portal-Environment"] == "development"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_the_environment_label_follows_the_configuration():
    with make_app("production") as h:
        assert h.login().json()["environment"] == "production"
        assert h.validate().json()["environment"] == "production"


# ---- settings, sessions, limiter


def env(**extra):
    return {"PORTAL_ENV": "development", "PORTAL_BASE_URL": "https://p.example.com", **extra}


def test_settings_defaults_and_production_rules():
    settings = AppSettings.from_env(env())
    assert settings.cookie_secure and settings.session_idle_seconds == 3600 and settings.allowed_origins == ()
    assert AppSettings.from_env(env(APP_COOKIE_SECURE="false")).cookie_secure is False
    with pytest.raises(ValueError, match="production"):
        AppSettings.from_env(env(PORTAL_ENV="production", APP_COOKIE_SECURE="false"))
    assert AppSettings.from_env(env(APP_ALLOWED_ORIGINS="https://a.example.com/, https://b.example.com")).allowed_origins == (
        "https://a.example.com", "https://b.example.com")
    for bad in ("a.example.com", "https://a.example.com/path"):
        with pytest.raises(ValueError, match="origins"):
            AppSettings.from_env(env(APP_ALLOWED_ORIGINS=bad))
    with pytest.raises(ValueError, match="PORTAL_ENV"):
        AppSettings.from_env({"PORTAL_BASE_URL": "https://p.example.com"})


def test_session_store_limits():
    clock = Clock()
    store = SessionStore(idle_seconds=100, max_sessions=3, clock=clock)
    ids = [store.create("t" * 64, {"id": i}, 1000)[0] for i in range(4)]
    assert store.get(ids[0]) is None and all(store.get(i) for i in ids[1:])  # the oldest was dropped
    clock.now += 101
    assert store.get(ids[1]) is None
    assert store.get(None) is None and store.get("unknown") is None


def test_reviews_per_session_are_capped():
    session = SessionStore(100, 10, Clock()).create("t" * 64, {}, 1000)[1]
    spec = BundleSpec(**SPEC)
    reviews = [session.add_review(spec, "h" * 64) for _ in range(MAX_REVIEWS_PER_SESSION + 5)]
    assert len(session.reviews) == MAX_REVIEWS_PER_SESSION
    assert reviews[0].review_id not in session.reviews and reviews[-1].review_id in session.reviews


def test_rate_limiter_window():
    clock = Clock()
    limiter = RateLimiter(2, 10, clock)
    assert [limiter.allow("a"), limiter.allow("a"), limiter.allow("a"), limiter.allow("b")] == [True, True, False, True]
    clock.now += 10
    assert limiter.allow("a") is True
