from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from pydantic import BaseModel, Field


class PortalMissingRxLabelItem(BaseModel):
    subcheck: Literal["prescription_missing_label"]
    presc_id: str
    status: str
    ship_method: str
    queueID: str | None
    updated_datetime: str
    label_error_date: str | None
    response: str | None


class PortalMissingOrderLabelItem(BaseModel):
    subcheck: Literal["order_missing_label"]
    order_id: str
    status: str
    location_id: str | None
    ship_method: str
    queueID: str | None
    updated_datetime: str
    label_error_date: str | None
    response: str | None


class PortalMissingUpsLabelResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[Annotated[
        PortalMissingRxLabelItem | PortalMissingOrderLabelItem,
        Field(discriminator="subcheck"),
    ]]


class PortalPossibleReprintItem(BaseModel):
    id: str
    type: str
    typeID: str
    status: str
    queueID: str | None
    error_count: str
    print_fetch_updated_date: str | None
    updated_datetime: str
    presc_status: str | None
    order_status: str | None


class PortalPossibleReprintResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[PortalPossibleReprintItem]


class PortalUnassignedJobItem(BaseModel):
    subcheck: Literal["unassigned_job"]
    id: str
    type: str
    typeID: str
    created_datetime: str
    presc_status: str | None
    order_status: str | None
    location_id: str | None


class PortalUnfinishedJobItem(BaseModel):
    subcheck: Literal["unfinished_job"]
    id: str
    type: str
    typeID: str
    status: str
    queueID: str | None
    error_count: str
    updated_datetime: str
    printer_names: str | None


class PortalWaitingQueueItem(BaseModel):
    subcheck: Literal["waiting_queue"]
    queueID: str | None
    waiting_count: str
    oldest_updated_datetime: str
    printer_names: str | None


class PortalStuckPrintJobsResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[Annotated[
        PortalUnassignedJobItem | PortalUnfinishedJobItem | PortalWaitingQueueItem,
        Field(discriminator="subcheck"),
    ]]


class PortalPaidOrderItem(BaseModel):
    order_id: str
    status: str
    location_id: str | None
    doc_id: str | None
    created_date: str
    amount: str | None
    transaction_id: str | None
    payment_created_date: str | None


class PortalPaidOrdersInCreatedResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[PortalPaidOrderItem]


class PortalPendingVendorOrderItem(BaseModel):
    order_id: str
    status: str
    location_id: str | None
    created_date: str
    vendor_driver: str
    vendor_order_status: str
    attempts: str


class PortalPendingVendorOrdersResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[PortalPendingVendorOrderItem]


class PortalMigrationsLockItem(BaseModel):
    lock_id: str
    name: str
    expiration: str


class PortalMigrationsLockResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[PortalMigrationsLockItem]


class PortalUnpaidRxItem(BaseModel):
    presc_id: str
    status: str
    doc_id: str | None
    bill_to: str | None
    created_date: str
    payment_status: str | None
    message: str | None
    amount: str | None
    payment_created_date: str | None


class PortalApprovedUnpaidRxResponse(BaseModel):
    total: int = Field(strict=True, ge=0)
    items: list[PortalUnpaidRxItem]


class PortalAlerts:
    def __init__(self, request: Callable[[str, str, str], Awaitable[object]]) -> None:
        self._request = request

    async def missing_ups_label(self, token: str) -> PortalMissingUpsLabelResponse:
        data = await self._request("GET", "/mcp/alerts/portal/missing-ups-label", token)
        return PortalMissingUpsLabelResponse.model_validate(data)

    async def possible_reprint(self, token: str) -> PortalPossibleReprintResponse:
        data = await self._request("GET", "/mcp/alerts/portal/possible-reprint", token)
        return PortalPossibleReprintResponse.model_validate(data)

    async def stuck_print_jobs(self, token: str) -> PortalStuckPrintJobsResponse:
        data = await self._request("GET", "/mcp/alerts/portal/stuck-print-jobs", token)
        return PortalStuckPrintJobsResponse.model_validate(data)

    async def paid_orders_in_created(self, token: str) -> PortalPaidOrdersInCreatedResponse:
        data = await self._request("GET", "/mcp/alerts/portal/paid-orders-in-created", token)
        return PortalPaidOrdersInCreatedResponse.model_validate(data)

    async def pending_vendor_orders(self, token: str) -> PortalPendingVendorOrdersResponse:
        data = await self._request("GET", "/mcp/alerts/portal/pending-vendor-orders", token)
        return PortalPendingVendorOrdersResponse.model_validate(data)

    async def migrations_lock(self, token: str) -> PortalMigrationsLockResponse:
        data = await self._request("GET", "/mcp/alerts/portal/migrations-lock", token)
        return PortalMigrationsLockResponse.model_validate(data)

    async def approved_unpaid_rx(self, token: str) -> PortalApprovedUnpaidRxResponse:
        data = await self._request("GET", "/mcp/alerts/portal/approved-unpaid-rx", token)
        return PortalApprovedUnpaidRxResponse.model_validate(data)
