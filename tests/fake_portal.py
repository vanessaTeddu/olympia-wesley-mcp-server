"""A small in-memory stand-in for the portal's /mcp API, following the contract we saw on dev.

It is not the portal: it implements just enough of the rules (known products, no duplicates, no controlled items,
a validation hash over the summary, idempotent create) to exercise the server's workflow.
"""

import hashlib
import json
from datetime import date
from typing import Any
from urllib.parse import urlencode

import httpx

TOKEN = "a1" * 32
OTHER_TOKEN = "b2" * 32

CATALOG = [
    {"product_id": 1661, "name": "Alpha - Lipoic Acid 25mg/ml", "sterile": True, "location_id": 1, "cold_ship": True, "controlled": 0, "active": True},
    {"product_id": 1127, "name": "Alcohol swabs (100ct) box", "location_id": 1, "cold_ship": False, "controlled": 0, "active": True, "category_id": 10, "is_supply": True},
    {"product_id": 1153, "name": "Anastrozole 0.25mg IR Capsules", "location_id": 1, "cold_ship": False, "controlled": 0, "active": True},
    {"product_id": 608, "name": "Anastrozole 0.5mg IR Capsules", "location_id": 1, "cold_ship": False, "controlled": 0, "active": True},
    {"product_id": 9001, "name": "Controlled Thing", "location_id": 1, "cold_ship": False, "controlled": 2, "active": True},
    {"product_id": 9002, "name": "Retired Thing", "location_id": 1, "cold_ship": False, "controlled": 0, "active": False},
]
OPTIONS = {
    "categories": [{"id": 15, "name": "IV Kits"}, {"id": 10, "name": "Other"}],
    "locations": [{"id": 1, "name": "Main"}],
    "units": [{"id": 4, "name": "KIT"}],
    "storage_instructions": [{"id": 3, "name": "Keep refrigerated"}],
}
RESELLERS = [
    {"id": 41, "name": "Brian Wilbert", "clinic": "Wilbert Health", "username": "bwilbert"},
    {"id": 42, "name": "Brian Wilson", "clinic": "Wilson Clinic", "username": "bwilson"},
]
ALWAYS_EXCLUDED = ["OTC", "Supplies", "DrugZone Supplies", "Third Party IV Supplies"]
FIELDS = {"title", "category", "sell", "cost", "minimum", "dispense_size", "concentration", "vial_count", "storage_instruction", "compounding_type", "components"}


def _json(status: int, body) -> httpx.Response:
    return httpx.Response(status, json=body)


def _error(status: int, code: str, message: str, details=None) -> httpx.Response:
    error = {"code": code, "message": message}
    if details:
        error["details"] = details
    return _json(status, {"error": error})


class FakePortal:
    def __init__(self) -> None:
        self.catalog = {p["product_id"]: dict(p) for p in CATALOG}
        self.requests: list[httpx.Request] = []
        self.created: list[dict] = []
        self._by_key: dict[str, dict] = {}
        self.sell_markup = 0  # raise it to change what validation sees, as a catalog change would
        self.revoked: set[str] = set()
        self.logins: list[dict] = []
        self.down = False  # simulate an outage
        self.kits = {9003}  # ids that exist in the portal but are kits, so they are not catalog products
        self.fail_next: tuple[int, str] | None = None  # make the next create fail with (status, code)
        self.existing_bundles: list[dict] = []  # bundles made before the test, as GET /mcp/bundles lists them
        self.bundle_dates = True  # False: an older portal that ignores the date filter and sends no created_at
        self.reports_rules = True  # False: an older portal whose summary has no 503A/503B or state restriction
        self.now = f"{date.today()} 10:00:00"  # created_at given to bundles created during the test
        self.report_error: tuple[int, str] | None = None  # make both report endpoints fail with (status, code)
        self.hide_totals = False  # the portal withholds totals from some users
        self.promo: dict | None = {  # None: an older portal that sends no promo block
            "order_count": 3, "code_count": 2, "estimated_orders": 1, "total_discount": 50.25, "total_after_promo": 950.25,
        }
        self.download_path: str | None = None  # override the Excel path the portal answers with
        self.proposals: list[dict] = []  # waiting for an administrator; only approve() saves one
        self.approve_path = "/reports/commission_rule_proposal/"
        self.saved_rules: dict[int, list[dict]] = {}  # reseller id -> every saved version, oldest first

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- routing

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        path = request.url.path
        if path == "/mcp/auth/login":
            return self._login(request)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token not in (TOKEN, OTHER_TOKEN) or token in self.revoked:
            return _error(401, "invalid_credentials", "Invalid or expired token")
        if path == "/mcp/auth/logout":
            self.revoked.add(token)
            return httpx.Response(204)
        if path in ("/mcp/resellers", "/mcp/reports/reseller-commission", "/mcp/reports/reseller-commission-payout"):
            return self._reports(request)
        if path == "/mcp/reports/commission-rules":
            return self._rules(request)
        if path == "/mcp/reports/commission-rules/proposals":
            return self._propose(request)
        if path == "/mcp/product-options":
            return _json(200, OPTIONS)
        if path == "/mcp/products":
            return self._products(request)
        if path.startswith("/mcp/products/"):
            return self._product(path.removeprefix("/mcp/products/"))
        if path == "/mcp/bundles/validate":
            return self._validate(request)
        if path == "/mcp/bundles" and request.method == "POST":
            return self._create(request)
        if path == "/mcp/bundles" and request.method == "GET":
            return self._bundles(request)
        if path.startswith("/mcp/bundles/") and path.removeprefix("/mcp/bundles/").isdigit():
            found = [c["bundle"] for c in self.created if c["bundle"]["product_id"] == int(path.rsplit("/", 1)[1])]
            return _json(200, found[0]) if found else _error(404, "not_found", "Bundle not found")
        return _json(404, {"status": False, "message": "Unknown method"})

    def _reports(self, request: httpx.Request) -> httpx.Response:
        if self.report_error:
            status, code = self.report_error
            return _error(status, code, f"report refused: {code}")
        params = request.url.params
        if request.url.path == "/mcp/resellers":
            q = params.get("q", "").lower()
            items = [r for r in RESELLERS if q in f"{r['name']} {r['clinic']} {r['username']}".lower()]
            return _json(200, {"items": items, "total": len(items)})
        found = [r for r in RESELLERS if str(r["id"]) == params["reseller_id"]]
        if not found:
            return _error(404, "not_found", "No active reseller has that ID")
        if request.url.path == "/mcp/reports/reseller-commission-payout":
            return self._payout(params, found[0])
        path = f"/reports/commission_report/{params['reseller_id']}/{params['from']}/{params['to']}/xlsx"
        body = {
            "reseller": found[0], "from": params["from"], "to": params["to"], "row_count": 240,
            "totals": None if self.hide_totals else {"sold": 1000.5, "cost": 1200.0, "difference": -199.5},
            "download_path": self.download_path or path,
        }
        if self.promo is not None:
            # Like the portal: the counts always, the money only when this user may see totals.
            body["promo"] = {**self.promo, "total_discount": None, "total_after_promo": None} if self.hide_totals else self.promo
        return _json(200, body)

    def _rules_body(self, reseller_id: int) -> dict:
        history = self.saved_rules.get(reseller_id, [])
        if not history:
            return {"version": None, "default_rate_pct": None, "product_rates": [], "saved_by": None, "saved_at": None, "note": None}
        return dict(history[-1])

    def _rules(self, request: httpx.Request) -> httpx.Response:
        if self.report_error:
            status, code = self.report_error
            return _error(status, code, f"report refused: {code}")
        if request.method == "GET":
            reseller_id = int(request.url.params["reseller_id"])
            found = [r for r in RESELLERS if r["id"] == reseller_id]
            if not found:
                return _error(404, "not_found", "No active reseller has that ID")
            return _json(200, {"reseller": found[0], "always_excluded": ALWAYS_EXCLUDED, **self._rules_body(reseller_id)})
        return _error(405, "method_not_allowed", "Rules are saved only from the approval page")

    def _propose(self, request: httpx.Request) -> httpx.Response:
        if self.report_error:
            status, code = self.report_error
            return _error(status, code, f"report refused: {code}")
        body = json.loads(request.content)
        current = self._rules_body(body["reseller_id"])
        if (current["version"] or 0) != body["expected_version"]:
            return _error(409, "rules_changed", "The saved rules changed since you were shown them. Nothing was proposed.", current)
        self.proposals.append(body)
        number = len(self.proposals)
        return _json(201, {"proposal_id": number, "approve_url": f"{self.approve_path}{number}", "expires_at": "2026-12-23 15:02:11"})

    def approve(self, proposal_id: int) -> None:
        """What an administrator's click on the portal page does. Not reachable over HTTP with a token."""
        body = self.proposals[proposal_id - 1]
        history = self.saved_rules.setdefault(body["reseller_id"], [])
        assert len(history) == body["expected_version"], "stale proposal"
        history.append({
            "version": len(history) + 1, "default_rate_pct": float(body["default_rate_pct"]),
            "product_rates": body.get("product_rates", []), "saved_by": 7, "saved_at": "2026-12-22 15:02:11",
            "note": body.get("note"),
        })

    def _payout(self, params: Any, reseller: dict) -> httpx.Response:
        if "rules_version" in params:
            current = self._rules_body(reseller["id"])
            if current["version"] is None:
                return _error(404, "not_found", "This reseller has no saved commission rules")
            if current["version"] != int(params["rules_version"]):
                return _error(409, "rules_changed", "The saved rules changed. Show the user the current rules and ask again.", current)
            default_rate, rates, extra = current["default_rate_pct"], current["product_rates"], []
            source = {"type": "saved", "version": current["version"], "saved_by": current["saved_by"], "saved_at": current["saved_at"]}
            query = {"rules_version": current["version"]}
        else:
            if "default_rate_pct" not in params:
                return _error(400, "invalid_input", "Give rules_version (saved rules) or default_rate_pct (rates for this run only)")
            default_rate = float(params["default_rate_pct"])
            rates = json.loads(params.get("product_rates", "[]"))
            extra = json.loads(params.get("extra_excluded_categories", "[]"))
            source = {"type": "one_off"}
            query = {k: v for k, v in params.items() if k in ("default_rate_pct", "product_rates", "extra_excluded_categories")}
        path = f"/reports/commission_report/{params['reseller_id']}/{params['from']}/{params['to']}/payout-xlsx"
        return _json(200, {
            "reseller": reseller, "from": params["from"], "to": params["to"],
            "rules_source": source,
            "rules": {
                "default_rate_pct": default_rate,
                "product_rates": [{"match": r["match"], "rate_pct": r["rate_pct"]} for r in rates],
                "excluded_categories": [*ALWAYS_EXCLUDED, *extra],
            },
            "summary": {"lines": 240, "products": 30, "excluded_lines": 12, "excluded_products": ["SubQ Syringes"]},
            "totals": None if self.hide_totals else {"sold": 1000.5, "excluded": 100.5, "commissionable": 900.0, "commission": 90.0},
            "by_category": [{"category": "Supplies", "excluded": True, "products": 1, "sold": None if self.hide_totals else 100.5}],
            "rate_groups": [{"rate_pct": default_rate, "products": 29, "sold": 900.0, "commission": 90.0}],
            "overrides": [{"match": r["match"], "rate_pct": r["rate_pct"], "products": [r["match"]], "excluded_products": []} for r in rates],
            "warnings": [],
            "download_path": self.download_path or path + "?" + urlencode(query),
        })

    def _login(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.logins.append(body)
        name, password = body.get("username"), body.get("password")
        if name == "locked":
            return _error(423, "account_locked", "Too many attempts. Try again later.")
        accounts = {"tester": ("pw", TOKEN, 7), "other": ("pw2", OTHER_TOKEN, 8)}
        if name not in accounts or accounts[name][0] != password:
            return _error(401, "invalid_credentials", "Invalid username or password")
        return _json(200, {"access_token": accounts[name][1], "expires_in": 28800, "user": {"id": accounts[name][2], "username": name}})

    def _bundles(self, request: httpx.Request) -> httpx.Response:
        """GET /mcp/bundles: newest first, with the q, status and (when bundle_dates) created date filters."""
        params = request.url.params
        made = [{"product_id": c["bundle"]["product_id"], "name": c["bundle"]["name"], "active": False,
                 "orderable": True, "component_count": len(c["bundle"]["components"]), "created_at": self.now}
                for c in self.created]
        rows = sorted([*self.existing_bundles, *made], key=lambda row: row["product_id"], reverse=True)
        q = params.get("q", "").casefold()
        rows = [row for row in rows if q in row["name"].casefold()]
        if params.get("status") in ("active", "inactive"):
            rows = [row for row in rows if row["active"] == (params["status"] == "active")]
        if self.bundle_dates:
            if "created_from" in params:
                rows = [row for row in rows if row["created_at"][:10] >= params["created_from"]]
            if "created_to" in params:
                rows = [row for row in rows if row["created_at"][:10] <= params["created_to"]]
        else:
            rows = [{key: value for key, value in row.items() if key != "created_at"} for row in rows]
        limit, offset = int(params.get("limit", 25)), int(params.get("offset", 0))
        return _json(200, {"items": rows[offset:offset + limit], "total": len(rows), "limit": limit, "offset": offset})

    def _products(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        q = params.get("q", "").casefold()
        include_inactive = params.get("include_inactive") == "1"
        items = [self._shape(p) for p in self.catalog.values()
                 if (p["active"] or include_inactive) and q in p["name"].casefold()]
        for field in ("category_id", "location_id"):
            if field in params:
                items = [p for p in items if p[field] == int(params[field])]
        limit, offset = int(params.get("limit", 25)), int(params.get("offset", 0))
        return _json(200, {"items": items[offset:offset + limit], "total": len(items), "limit": limit, "offset": offset})

    @staticmethod
    def _shape(product: dict) -> dict:
        return {"label_name": "", "dispense_size": "", "concentration": "", "category_id": 3,
                "visibility": "prescriptions", "kit_component_only": False, "sell": "9.00",
                "compounding_type": "503A", "is_supply": False, **product}

    def _product(self, raw_id: str) -> httpx.Response:
        """GET /mcp/products/{id}: any catalog product, active or not; kits and unknown ids are 404."""
        if not raw_id.isdigit():
            return _error(400, "invalid_input", "product_id must be a whole number")
        product = self.catalog.get(int(raw_id))
        if product is None or int(raw_id) in self.kits:
            return _error(404, "not_found", "Product not found")
        return _json(200, self._shape(product))

    # -- validation and create

    def _check(self, body: dict) -> dict:
        errors, warnings = [], []
        for key in body:
            if key not in FIELDS and key != "validation_hash":
                errors.append({"field": key, "code": "unknown_field", "message": "This field is not accepted."})
        if not isinstance(body.get("title"), str) or not body["title"].strip():
            errors.append({"field": "title", "code": "required", "message": "A title is required."})
        if body.get("category") not in {c["id"] for c in OPTIONS["categories"]}:
            errors.append({"field": "category", "code": "invalid_category", "message": "Category is not an active main category."})
        components = body.get("components") or []
        seen = set()
        for index, item in enumerate(components):
            product = self.catalog.get(item.get("product_id"))
            field = f"components.{index}"
            if product is None or not product["active"]:
                errors.append({"field": field, "code": "not_found", "message": "Product is not available."})
            elif product["controlled"]:
                errors.append({"field": field, "code": "controlled", "message": "Controlled products cannot be components."})
            kind = body.get("compounding_type", "503B")
            if product is not None and not product.get("is_supply") and product.get("compounding_type", "503A") != kind:
                errors.append({"field": field, "code": f"component_not_{kind.lower()}", "message": f"A {kind} bundle can only contain {kind} products and supplies."})
            if item.get("product_id") in seen:
                errors.append({"field": field, "code": "duplicate_component", "message": "Product is listed twice."})
            seen.add(item.get("product_id"))
        if errors:
            return {"errors": errors, "warnings": warnings, "summary": None, "hash": None}

        cold = any(self.catalog[i["product_id"]]["cold_ship"] for i in components)
        if cold and "storage_instruction" not in body:
            warnings.append({"field": "storage_instruction", "code": "storage_instruction_missing", "message": "Ships cold with no storage instruction."})
        if "compounding_type" not in body:
            warnings.append({"field": "compounding_type", "code": "compounding_type_not_set", "message": "It will be saved as 503B."})
        warnings.append({"field": "restricted_states", "code": "state_restricted", "message": "This bundle will be blocked in California (CA). Staff can change this in the portal."})
        vials = sum(i["quantity"] for i in components
                    if self.catalog[i["product_id"]].get("sterile") and not self.catalog[i["product_id"]].get("is_supply"))
        summary = {
            "name": body["title"].strip(), "category": body["category"], "cold_ship": int(cold),
            "sell": body.get("sell", 0) + self.sell_markup, "vial_count": body.get("vial_count", vials),
            "components": [{"product_id": i["product_id"], "quantity": i["quantity"]} for i in components],
            "compounding_type": body.get("compounding_type", "503B"),
            "restricted_states": ["CA"],
        }
        if not self.reports_rules:
            del summary["compounding_type"], summary["restricted_states"]
        digest = hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()
        return {"errors": [], "warnings": warnings, "summary": summary, "hash": digest}

    def _validate(self, request: httpx.Request) -> httpx.Response:
        check = self._check(json.loads(request.content))
        return _json(200, {"valid": not check["errors"], "errors": check["errors"], "warnings": check["warnings"],
                           "duplicates": [], "summary": check["summary"], "validation_hash": check["hash"]})

    def _create(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("Idempotency-Key", "")
        if len(key) < 16:
            return _error(400, "invalid_input", "An Idempotency-Key header is required.")
        if self.fail_next:
            status, code = self.fail_next
            self.fail_next = None
            return _error(status, code, f"simulated {code}")
        body = json.loads(request.content)
        given = body.get("validation_hash", "")
        owner = request.headers["Authorization"]
        if (owner, key) in self._by_key:
            return _json(200, {**self._by_key[(owner, key)], "replayed": True})
        check = self._check(body)
        if check["errors"]:
            return _error(422, "validation_failed", "The bundle does not pass validation. Nothing was created.",
                          {"errors": check["errors"], "warnings": check["warnings"]})
        if check["hash"] != given:
            return _error(409, "validation_changed", "The bundle is not what was approved.",
                          {"validation_hash": check["hash"], "warnings": check["warnings"], "summary": check["summary"]})
        product_id = 2000 + len(self.created)
        response = {
            "created": True, "replayed": False, "validation_hash": given, "warnings": check["warnings"],
            "bundle": {"product_id": product_id, "name": check["summary"]["name"], "active": False, "is_bundle": True,
                       "components": check["summary"]["components"], "compounding_type": check["summary"]["compounding_type"],
                       "restricted_states": check["summary"]["restricted_states"]},
        }
        self.created.append(response)
        self._by_key[(owner, key)] = response
        return _json(201, response)
