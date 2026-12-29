from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from pydantic import BaseModel, Field


class _SiFailureItem(BaseModel):
    presc_id: str
    id: str
    prod_id: str
    ps_driver: str
    attempts: str
    message: str | None
    httpCode: str | None
    error: str | None
    request_time: str | None


class SiRxSendFailureItem(_SiFailureItem):
    subcheck: Literal["rx_send_failure"]
    ps_status: str


class SiOrderFailureItem(_SiFailureItem):
    subcheck: Literal["order_creation_failure"]
    ship_state: str | None
    ps_order_status: str


class SiSubmissionFailuresResponse(BaseModel):
    total: int = Field(strict=True, ge=0, description="Number of failed submission steps.")
    items: list[Annotated[SiRxSendFailureItem | SiOrderFailureItem, Field(discriminator="subcheck")]]


class SiMissingRxIdItem(BaseModel):
    presc_id: str
    id: str
    prod_id: str
    ps_driver: str
    ps_script_response_id: str | None
    created_date: str


class SiMissingRxIdResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiMissingRxIdItem]


class SiStalledOrderItem(BaseModel):
    presc_id: str
    ps_order_id: str
    ps_driver: str
    status: str
    created_date: str
    request_time: str | None


class SiStalledOrdersResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiStalledOrderItem]


class _SiLockItem(BaseModel):
    lock_id: str
    name: str
    expiration: str
    presc_id: str


class SiOrderOrPdfLockItem(_SiLockItem):
    subcheck: Literal["order_or_pdf_lock"]
    status: str


class SiSendLockItem(_SiLockItem):
    subcheck: Literal["rx_send_lock"]
    ps_status: str


class SiStuckLocksResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[Annotated[SiOrderOrPdfLockItem | SiSendLockItem, Field(discriminator="subcheck")]]


class SiMissingPatientLinkItem(BaseModel):
    presc_id: str
    patient_id: str
    uuid: str | None
    ps_patient_id: str | None
    ps_driver: str
    created_date: str


class SiMissingPatientLinkResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiMissingPatientLinkItem]


class SiPatientMismatchItem(BaseModel):
    presc_id: str
    patient_id: str
    ps_patient_id: str | None
    ps_driver: str
    message: str | None
    error: str | None
    request_time: str | None


class SiWrongPatientResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiPatientMismatchItem]


class SiOrderErrorItem(BaseModel):
    presc_id: str
    ps_order_id: str
    ps_driver: str
    error: str | None
    request_time: str | None


class SiOrderMissingItemsResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiOrderErrorItem]


class SiMissingRxPdfItem(BaseModel):
    presc_id: str
    id: str
    ps_status: str
    size: str | None
    created_date: str


class SiMissingRxPdfResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiMissingRxPdfItem]


class SiStuckSubmissionItem(BaseModel):
    presc_id: str
    id: str
    prod_id: str
    ps_driver: str
    ps_status: str
    attempts: str
    created_date: str


class SiStuckSubmissionsResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiStuckSubmissionItem]


class SiInsufficientQtyItem(BaseModel):
    presc_id: str
    id: str
    prod_id: str
    qty: str | None
    ps_script_id: str
    message: str | None
    error: str | None
    request_time: str | None


class SiInsufficientQtyResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiInsufficientQtyItem]


class SiReplacementMissingOriginalItem(BaseModel):
    presc_id: str
    parent_id: str | None
    prod_id: str
    ps_driver: str
    ps_status: str
    created_date: str


class SiReplacementMissingOriginalResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiReplacementMissingOriginalItem]


class SiPossibleDuplicateRxItem(BaseModel):
    presc_id: str
    ps_status_id: str
    action: str
    created_date: str
    request_time: str | None
    httpCode: str | None
    error: str | None


class SiPossibleDuplicateRxResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiPossibleDuplicateRxItem]


class SiNeverQueuedItem(BaseModel):
    presc_id: str
    status: str
    type: str
    created_date: str


class SiNeverQueuedResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiNeverQueuedItem]


class SiInboundRxFailureItem(BaseModel):
    id: str
    received_at: str
    customer_user_id: str | None
    vendor_rx_id: str | None
    vendor_rx_number: str | None
    status: str
    notes: str | None


class SiInboundRxFailedResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiInboundRxFailureItem]


class SiCronBacklogItem(BaseModel):
    subcheck: Literal["rx_send_inactivity", "order_creation_inactivity"]
    waiting_count: str
    oldest_created_date: str


class SiCronInactivityResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiCronBacklogItem]


class SiClarificationHoldItem(BaseModel):
    presc_id: str
    status: str
    pre_clarification_status: str
    created_date: str


class SiClarificationHoldResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiClarificationHoldItem]


class SiMissingProviderAddressItem(BaseModel):
    presc_id: str
    id: str
    ps_driver: str
    status: str
    doc_id: str
    clinic_name: str | None
    request_time: str | None
    provider_address_xml: str | None


class SiMissingProviderAddressResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[SiMissingProviderAddressItem]


class SiAlerts:
    def __init__(self, request: Callable[[str, str, str], Awaitable[object]]) -> None:
        self._request = request

    async def submission_failures(self, token: str) -> SiSubmissionFailuresResponse:
        data = await self._request("GET", "/mcp/alerts/si/submission-failures", token)
        return SiSubmissionFailuresResponse.model_validate(data)

    async def missing_rx_id(self, token: str) -> SiMissingRxIdResponse:
        data = await self._request("GET", "/mcp/alerts/si/missing-rx-id", token)
        return SiMissingRxIdResponse.model_validate(data)

    async def stalled_orders(self, token: str) -> SiStalledOrdersResponse:
        data = await self._request("GET", "/mcp/alerts/si/stalled-orders", token)
        return SiStalledOrdersResponse.model_validate(data)

    async def stuck_locks(self, token: str) -> SiStuckLocksResponse:
        data = await self._request("GET", "/mcp/alerts/si/stuck-locks", token)
        return SiStuckLocksResponse.model_validate(data)

    async def missing_patient_link(self, token: str) -> SiMissingPatientLinkResponse:
        data = await self._request("GET", "/mcp/alerts/si/missing-patient-link", token)
        return SiMissingPatientLinkResponse.model_validate(data)

    async def wrong_patient(self, token: str) -> SiWrongPatientResponse:
        data = await self._request("GET", "/mcp/alerts/si/wrong-si-patient", token)
        return SiWrongPatientResponse.model_validate(data)

    async def order_missing_items(self, token: str) -> SiOrderMissingItemsResponse:
        data = await self._request("GET", "/mcp/alerts/si/order-missing-items", token)
        return SiOrderMissingItemsResponse.model_validate(data)

    async def missing_rx_pdf(self, token: str) -> SiMissingRxPdfResponse:
        data = await self._request("GET", "/mcp/alerts/si/missing-rx-pdf", token)
        return SiMissingRxPdfResponse.model_validate(data)

    async def stuck_submissions(self, token: str) -> SiStuckSubmissionsResponse:
        data = await self._request("GET", "/mcp/alerts/si/stuck-submissions", token)
        return SiStuckSubmissionsResponse.model_validate(data)

    async def insufficient_qty(self, token: str) -> SiInsufficientQtyResponse:
        data = await self._request("GET", "/mcp/alerts/si/insufficient-qty", token)
        return SiInsufficientQtyResponse.model_validate(data)

    async def replacement_missing_original(self, token: str) -> SiReplacementMissingOriginalResponse:
        data = await self._request("GET", "/mcp/alerts/si/replacement-missing-original", token)
        return SiReplacementMissingOriginalResponse.model_validate(data)

    async def possible_duplicate_rx(self, token: str) -> SiPossibleDuplicateRxResponse:
        data = await self._request("GET", "/mcp/alerts/si/possible-duplicate-rx", token)
        return SiPossibleDuplicateRxResponse.model_validate(data)

    async def never_queued(self, token: str) -> SiNeverQueuedResponse:
        data = await self._request("GET", "/mcp/alerts/si/never-queued", token)
        return SiNeverQueuedResponse.model_validate(data)

    async def inbound_rx_failed(self, token: str) -> SiInboundRxFailedResponse:
        data = await self._request("GET", "/mcp/alerts/si/inbound-rx-failed", token)
        return SiInboundRxFailedResponse.model_validate(data)

    async def cron_inactivity(self, token: str) -> SiCronInactivityResponse:
        data = await self._request("GET", "/mcp/alerts/si/cron-inactivity", token)
        return SiCronInactivityResponse.model_validate(data)

    async def clarification_hold(self, token: str) -> SiClarificationHoldResponse:
        data = await self._request("GET", "/mcp/alerts/si/clarification-hold", token)
        return SiClarificationHoldResponse.model_validate(data)

    async def missing_provider_address(self, token: str) -> SiMissingProviderAddressResponse:
        data = await self._request("GET", "/mcp/alerts/si/missing-provider-address", token)
        return SiMissingProviderAddressResponse.model_validate(data)
