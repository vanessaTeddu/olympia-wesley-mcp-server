"""Keep and confirm demo bundles for the lifetime of one server process."""

from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel

from bundles.draft import (
    BundleDraft,
    BundleItem,
    DraftItemRequest,
    build_bundle_draft_from_ids,
    validate_items_from_ids,
)


class ConfirmedBundle(BaseModel):
    bundle_id: UUID
    draft_id: UUID
    version: int
    status: Literal["CONFIRMED"] = "CONFIRMED"
    items: list[BundleItem]


class BundleService:
    def __init__(self) -> None:
        self._drafts: dict[UUID, BundleDraft] = {}
        self._confirmed: dict[UUID, ConfirmedBundle] = {}
        # Serialize version checks and writes so an edit and confirmation cannot race.
        self._lock = Lock()

    def create_draft(self, items: list[DraftItemRequest]) -> BundleDraft:
        draft = build_bundle_draft_from_ids(items)
        with self._lock:
            # Keep caller-owned models separate from the stored draft.
            self._drafts[draft.draft_id] = draft.model_copy(deep=True)
        return draft

    def confirm(self, draft_id: UUID, version: int) -> ConfirmedBundle:
        with self._lock:
            draft = self._get_draft(draft_id)
            self._check_version(draft, version)

            confirmed = self._confirmed.get(draft_id)
            if confirmed is not None:
                # A retry returns the original confirmation even if stock has since changed.
                return confirmed.model_copy(deep=True)

            items = validate_items_from_ids(
                DraftItemRequest(product_id=item.product_id, quantity=item.quantity)
                for item in draft.items
            )
            if items != draft.items:
                raise ValueError("Catalog details changed. Create and review a new draft.")

            confirmed = ConfirmedBundle(
                bundle_id=uuid4(), draft_id=draft_id, version=version, items=items
            )
            self._confirmed[draft_id] = confirmed
            return confirmed.model_copy(deep=True)

    def get_draft(self, draft_id: UUID) -> BundleDraft:
        with self._lock:
            return self._get_draft(draft_id).model_copy(deep=True)

    def update_draft(
        self, draft_id: UUID, version: int, items: list[DraftItemRequest]
    ) -> BundleDraft:
        """Replace the item list and advance the version after validation succeeds."""
        with self._lock:
            draft = self._get_draft(draft_id)
            self._check_version(draft, version)
            if draft_id in self._confirmed:
                raise ValueError("This draft is already confirmed. Create a new draft to make changes.")
            updated = BundleDraft(
                draft_id=draft_id,
                version=draft.version + 1,
                items=validate_items_from_ids(items),
            )
            self._drafts[draft_id] = updated
            return updated.model_copy(deep=True)

    def _get_draft(self, draft_id: UUID) -> BundleDraft:
        draft = self._drafts.get(draft_id)
        if draft is None:
            raise ValueError("Draft not found. Create a new draft.")
        return draft

    @staticmethod
    def _check_version(draft: BundleDraft, version: int) -> None:
        if version != draft.version:
            raise ValueError(f"Draft version mismatch. Retrieve and review version {draft.version}.")
