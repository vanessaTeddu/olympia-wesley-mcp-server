import asyncio
import re
from unittest.mock import Mock

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from alerts_mcp.instructions import MAX_LENGTH, server_instructions
from alerts_mcp.server import create_server
from fake_portal import TOKEN
from portal.client import PortalClient
from test_mcp_server import Harness


def test_alerts_status():
    async def check():
        portal = Mock(spec=PortalClient)
        server = create_server(portal, "development", token_for=lambda ctx: "fake")
        tools = await server.list_tools()
        assert {tool.name for tool in tools} == {"alerts_status", *(check[0] for check in CHECKS)}
        assert all(tool.annotations.read_only_hint for tool in tools)
        result = await server.call_tool("alerts_status", {})
        assert "development" in result.content[0].text
        assert not portal.mock_calls

    asyncio.run(check())


COMMON = {
    "presc_id": "001", "id": "002", "prod_id": "003", "ps_driver": "test", "attempts": "02",
    "message": None, "httpCode": "503", "error": None, "request_time": None,
}
RX = {**COMMON, "subcheck": "rx_send_failure", "ps_status": "failed"}
ORDER = {**COMMON, "subcheck": "order_creation_failure", "ps_order_status": "failed", "ship_state": None}


BASE = {"presc_id": "001", "ps_driver": "test", "created_date": "2026-12-01"}
MISSING = {**BASE, "id": "002", "prod_id": "003", "ps_script_response_id": None}
STALLED = {**BASE, "ps_order_id": "004", "status": "pending", "request_time": None}
LOCK = {"lock_id": "01", "name": "test", "expiration": "2026-12-01", "presc_id": "001"}
PATIENT = {"presc_id": "001", "patient_id": "005", "ps_patient_id": None, "ps_driver": "test"}
ORDER_ERROR = {"presc_id": "001", "ps_order_id": "004", "ps_driver": "test", "request_time": None}
PDF = {"presc_id": "001", "id": "002", "ps_status": "pending", "created_date": "2026-12-01"}
BACKLOG = {"waiting_count": "12", "oldest_created_date": "2026-12-01"}
SI_CHECKS = [
    ("si_submission_failures", "submission-failures", [RX, ORDER]),
    ("si_missing_rx_id", "missing-rx-id", [MISSING]),
    ("si_stalled_orders", "stalled-orders", [STALLED]),
    ("si_stuck_locks", "stuck-locks", [
        {**LOCK, "subcheck": "order_or_pdf_lock", "status": "pending"},
        {**LOCK, "subcheck": "rx_send_lock", "ps_status": "queued"},
    ]),
    ("si_missing_patient_link", "missing-patient-link", [{**PATIENT, "created_date": "2026-12-01", "uuid": None}]),
    ("si_wrong_patient", "wrong-si-patient", [{**PATIENT, "message": "Mismatch", "error": None, "request_time": None}]),
    ("si_order_missing_items", "order-missing-items", [{**ORDER_ERROR, "error": "Check items"}]),
    ("si_missing_rx_pdf", "missing-rx-pdf", [{**PDF, "size": None}, {**PDF, "size": "0"}]),
    ("si_stuck_submissions", "stuck-submissions", [
        {"presc_id": "001", "id": "002", "prod_id": "003", "ps_driver": "test", "ps_status": "queued",
         "attempts": "02", "created_date": "2026-12-01"},
    ]),
    ("si_insufficient_qty", "insufficient-qty", [
        {"presc_id": "001", "id": "002", "prod_id": "003", "qty": None, "ps_script_id": "004", "message":
         None, "error": None, "request_time": None},
    ]),
    ("si_replacement_missing_original", "replacement-missing-original", [
        {"presc_id": "001", "parent_id": None, "prod_id": "003", "ps_driver": "test", "ps_status": "queued",
         "created_date": "2026-12-01"},
    ]),
    ("si_possible_duplicate_rx", "possible-duplicate-rx", [
        {"presc_id": "001", "ps_status_id": "005", "action": "queue", "created_date": "2026-12-01",
         "request_time": None, "httpCode": None, "error": None},
    ]),
    ("si_never_queued", "never-queued", [
        {"presc_id": "001", "status": "pending", "type": "test", "created_date": "2026-12-01"},
    ]),
    ("si_inbound_rx_failed", "inbound-rx-failed", [
        {"id": "002", "received_at": "2026-12-01", "customer_user_id": None, "vendor_rx_id": None,
         "vendor_rx_number": None, "status": "pending", "notes": None},
    ]),
    ("si_cron_inactivity", "cron-inactivity", [
        {**BACKLOG, "subcheck": "rx_send_inactivity"},
        {**BACKLOG, "subcheck": "order_creation_inactivity"},
    ]),
    ("si_clarification_hold", "clarification-hold", [
        {"presc_id": "001", "status": "pending", "pre_clarification_status": "processing", "created_date":
         "2026-12-01"},
    ]),
    ("si_missing_provider_address", "missing-provider-address", [
        {"presc_id": "001", "id": "002", "ps_driver": "test", "status": "pending", "doc_id": "006",
         "clinic_name": None, "request_time": None, "provider_address_xml": None},
    ]),
]
PORTAL_CHECKS = [
    ("portal_missing_ups_label", "portal/missing-ups-label", [
        {
            "subcheck": "prescription_missing_label", "presc_id": "001", "status": "created",
            "ship_method": "UPS", "queueID": None, "updated_datetime": "2026-12-01", "label_error_date": None,
            "response": None,
        },
        {
            "subcheck": "order_missing_label", "order_id": "002", "status": "created", "location_id": None,
            "ship_method": "UPS", "queueID": None, "updated_datetime": "2026-12-01", "label_error_date": None,
            "response": None,
        },
    ]),
    ("portal_possible_reprint", "portal/possible-reprint", [
        {
            "id": "003", "type": "order", "typeID": "002", "status": "created", "queueID": None,
            "error_count": "0", "print_fetch_updated_date": None, "updated_datetime": "2026-12-01",
            "presc_status": None, "order_status": None,
        },
    ]),
    ("portal_stuck_print_jobs", "portal/stuck-print-jobs", [
        {
            "subcheck": "unassigned_job", "id": "003", "type": "prescription", "typeID": "002",
            "created_datetime": "2026-12-01", "presc_status": None, "order_status": None, "location_id": None,
        },
        {
            "subcheck": "unfinished_job", "id": "003", "type": "order", "typeID": "002", "status": "created",
            "queueID": None, "error_count": "0", "updated_datetime": "2026-12-01", "printer_names": None,
        },
        {
            "subcheck": "waiting_queue", "queueID": None, "waiting_count": "40",
            "oldest_updated_datetime": "2026-12-01", "printer_names": None,
        },
    ]),
    ("portal_paid_orders_in_created", "portal/paid-orders-in-created", [
        {
            "order_id": "002", "status": "created", "location_id": None, "doc_id": None,
            "created_date": "2026-12-01", "amount": "15.00", "transaction_id": None,
            "payment_created_date": None,
        },
    ]),
    ("portal_pending_vendor_orders", "portal/pending-vendor-orders", [
        {
            "order_id": "002", "status": "created", "location_id": None, "created_date": "2026-12-01",
            "vendor_driver": "test", "vendor_order_status": "sent", "attempts": "1",
        },
    ]),
    ("portal_migrations_lock", "portal/migrations-lock", [
        {
            "lock_id": "004", "name": "migrations", "expiration": "2026-12-01",
        },
    ]),
    ("portal_approved_unpaid_rx", "portal/approved-unpaid-rx", [
        {
            "presc_id": "001", "status": "approved", "doc_id": None, "bill_to": None,
            "created_date": "2026-12-01", "payment_status": None, "message": None, "amount": None,
            "payment_created_date": None,
        },
    ]),
]
CHECKS = [(tool, f"si/{path}", rows) for tool, path, rows in SI_CHECKS] + PORTAL_CHECKS


@pytest.mark.parametrize("environment", ["development", "staging", "production"])
@pytest.mark.parametrize("oauth", [True, False])
def test_alert_instructions(environment, oauth):
    public_url = "https://alerts.example.com" if oauth else None
    server = create_server(Mock(spec=PortalClient), environment, public_url=public_url)
    text = server_instructions(environment, oauth)
    assert server.instructions == text
    assert len(text) <= MAX_LENGTH
    assert f"the {environment.upper()} portal" in text
    assert ("real data" in text) == (environment == "production")
    assert ("a test environment" in text) == (environment != "production")
    assert ("reconnect the connector" if oauth else "new token") in text


def test_shared_alert_instructions():
    server = create_server(Mock(spec=PortalClient), "development", token_for=lambda ctx: "fake")
    instructions = server.instructions
    tools = asyncio.run(server.list_tools())
    assert set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", instructions)) == {tool.name for tool in tools}
    assert "Never guess contact details" in instructions
    assert "Only recommend actions explicitly authorized for this finding" in instructions
    assert "No backup listed? Say so and stop." in instructions
    assert "Never suggest undocumented alternatives, even as examples" in instructions
    assert "Base findings only on tool results and user-provided facts" in instructions
    assert "Keep possible risks distinct from confirmed impact" in instructions
    assert "Use placeholders for missing values" in instructions
    assert "daily" not in instructions.lower() and "anytime" not in instructions.lower()
    assert "do not recommend Rx ReQueue" in instructions
    assert "Apply exceptions and no-requeue rules before defaults" in instructions
    assert "Print jobs and inbound logs" in instructions
    assert "Before any Rx or Order ReQueue" in instructions and "look up the Rx in SI" in instructions
    assert "/pharmacy/queue > Timeline" in instructions
    assert "David" in instructions and "Timeline editor access" in instructions
    assert "successful empty result" in instructions and "unknown" in instructions
    assert "Dev means send David the Rx or order number" in instructions


def test_portal_guidance_is_visible_in_tool_discovery():
    server = create_server(Mock(spec=PortalClient), "development", token_for=lambda ctx: "fake")
    descriptions = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(server.list_tools())}
    guidance = {
        "portal_missing_ups_label": ("last label error", "without saving an error", "Ignore UPS Gold", "New Shipment first", "Re-Queue the print job only"),
        "portal_possible_reprint": ("print_fetch_updated_date", "presc_status", "order_status", "requested a reprint", "stop the second print"),
        "portal_stuck_print_jobs": (
            "printer and print page", "Escalate to David only for unassigned_job",
            "Queue age alone never triggers escalation",
        ),
        "portal_paid_orders_in_created": ("Confirm payment first", "David", "status correction"),
        "portal_pending_vendor_orders": ("vendor_driver", "confirm directly with DrugZone", "processing"),
        "portal_migrations_lock": ("David immediately", "lock_id", "take the site down"),
        "portal_approved_unpaid_rx": ("Rx created_date", "latest card attempt", "no attempt is recorded", "card decline", "patient team"),
    }
    for name, phrases in guidance.items():
        assert all(phrase in descriptions[name] for phrase in phrases), name
        assert not any(word in descriptions[name].lower() for word in ("daily", "anytime", "once a day"))


def test_si_guidance_is_visible_in_tool_discovery():
    server = create_server(Mock(spec=PortalClient), "development", token_for=lambda ctx: "fake")
    descriptions = {tool.name: tool.description for tool in asyncio.run(server.list_tools())}
    assert "order_inpharmacy" in descriptions["si_stalled_orders"] and "order_shipped" in descriptions["si_stalled_orders"]
    assert "null uuid" in descriptions["si_missing_patient_link"]
    assert 'size of "0"' in descriptions["si_missing_rx_pdf"]
    assert "Rx created_date" in descriptions["si_clarification_hold"]
    assert "provider_address_xml" in descriptions["si_missing_provider_address"]
    failures = descriptions["si_submission_failures"]
    for follow_up in ("si_wrong_patient", "si_insufficient_qty", "si_replacement_missing_original"):
        assert follow_up in failures and follow_up in descriptions
    assert "ambiguous follow-up" in failures and "unidentified cause" in failures
    assert "ship_state CA" in failures and "Do not requeue" in failures
    assert "parent_id" in descriptions["si_replacement_missing_original"]
    assert "Do not requeue" in descriptions["si_order_missing_items"]
    assert "David immediately" in descriptions["si_cron_inactivity"]
    assert "/pharmacy/surescripts-log" in descriptions["si_inbound_rx_failed"]
    assert "/prescriptions/review-clarification/{presc_id}" in descriptions["si_clarification_hold"]


@pytest.mark.parametrize("tool, path, rows", CHECKS)
@pytest.mark.parametrize("empty", [True, False])
def test_alert(tool, path, rows, empty):
    items = [] if empty else rows
    body = {"items": items, "total": len(items)}

    def respond(request):
        assert request.method == "GET"
        assert str(request.url) == f"https://portal.test/mcp/alerts/{path}"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json=body)

    harness = Harness(httpx.MockTransport(respond), factory=create_server)
    assert asyncio.run(harness.call(tool)) == body


@pytest.mark.parametrize("tool, item", [
    ("si_missing_rx_id", {key: value for key, value in MISSING.items() if key != "ps_script_response_id"}),
    ("si_stalled_orders", {key: value for key, value in STALLED.items() if key != "request_time"}),
    ("si_submission_failures", {**RX, "subcheck": "unknown"}),
    ("si_submission_failures", {**RX, "subcheck": "order_creation_failure"}),
    ("si_submission_failures", {key: value for key, value in ORDER.items() if key != "ship_state"}),
    ("si_submission_failures", {**RX, "attempts": 2}),
    ("si_stuck_locks", {**LOCK, "subcheck": "rx_send_lock", "status": "pending"}),
    ("si_missing_patient_link", {**PATIENT, "created_date": "2026-12-01"}),
    ("si_wrong_patient", {**PATIENT, "message": None, "error": None}),
    ("si_order_missing_items", ORDER_ERROR),
    ("si_missing_rx_pdf", {**PDF, "size": 0}),
    ("si_cron_inactivity", {**BACKLOG, "subcheck": "unknown"}),
    ("portal_missing_ups_label", {**PORTAL_CHECKS[0][2][0], "subcheck": "order_missing_label"}),
    ("portal_stuck_print_jobs", {**PORTAL_CHECKS[2][2][2], "waiting_count": 40}),
])
def test_alert_rejects_invalid_rows(tool, item):
    def respond(request):
        return httpx.Response(200, json={"total": 1, "items": [item]})

    harness = Harness(httpx.MockTransport(respond), factory=create_server)
    with pytest.raises(ToolError):
        asyncio.run(harness.call(tool))


@pytest.mark.parametrize("status", [401, 403, 503, 200])
@pytest.mark.parametrize("tool", [check[0] for check in CHECKS])
def test_alert_does_not_report_a_failed_query_as_healthy(status, tool):
    def respond(request):
        return httpx.Response(status, json={"error": {"code": "test_error", "message": "Unavailable"}})

    harness = Harness(httpx.MockTransport(respond), factory=create_server)
    with pytest.raises(ToolError):
        asyncio.run(harness.call(tool))
