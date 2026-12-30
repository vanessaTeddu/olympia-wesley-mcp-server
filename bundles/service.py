"""Keep bundle drafts for the life of one server process and create the approved ones in the portal.

Every draft belongs to the person who made it: to `owner` when the caller names one (needed when a person's portal
token changes while they work), otherwise to the token that made it. The portal's validation hash never leaves this module:
confirm sends the hash stored with the version the user approved, so the model cannot supply or change it.
"""

import asyncio
import hashlib
from dataclasses import dataclass
from uuid import UUID, uuid4

from bundles.draft import BundleDraft, BundleSpec, ConfirmedBundle
from portal.client import PortalClient, PortalError, ValidationResult, require_current_rules, validation_from_refusal

MAX_DRAFTS = 1000  # oldest are dropped first, so a long-running process cannot grow without limit


@dataclass
class _Stored:
    draft: BundleDraft
    owner: str
    validation_hash: str | None
    confirmed: ConfirmedBundle | None = None


class BundleService:
    def __init__(self, portal: PortalClient, environment: str) -> None:
        self._portal = portal
        self._environment = environment
        self._drafts: dict[UUID, _Stored] = {}
        # One request at a time per draft, so an edit and a confirmation cannot race. Held across portal calls.
        self._locks: dict[UUID, asyncio.Lock] = {}

    async def create_draft(self, token: str, spec: BundleSpec, *, owner: str | None = None) -> BundleDraft:
        result = await self._portal.validate_bundle(token, spec.to_portal())
        draft_id = uuid4()
        self._remember(draft_id, self._view(draft_id, 1, spec, result), owner or self._owner(token), result)
        return self._drafts[draft_id].draft.model_copy(deep=True)

    async def get_draft(self, token: str, draft_id: UUID, *, owner: str | None = None) -> BundleDraft:
        return self._get(owner or self._owner(token), draft_id).draft.model_copy(deep=True)

    async def update_draft(
        self, token: str, draft_id: UUID, version: int, spec: BundleSpec, *, owner: str | None = None
    ) -> BundleDraft:
        """Replace the whole bundle, validate it again, and advance the version."""
        async with self._lock(draft_id):
            stored = self._get(owner or self._owner(token), draft_id)
            self._check_version(stored.draft, version)
            if stored.confirmed is not None:
                raise ValueError("This draft is already created in the portal. Create a new draft to make changes.")
            result = await self._portal.validate_bundle(token, spec.to_portal())
            self._remember(draft_id, self._view(draft_id, stored.draft.version + 1, spec, result), stored.owner, result)
            return self._drafts[draft_id].draft.model_copy(deep=True)

    async def confirm(self, token: str, draft_id: UUID, version: int, *, owner: str | None = None) -> ConfirmedBundle:
        async with self._lock(draft_id):
            stored = self._get(owner or self._owner(token), draft_id)
            self._check_version(stored.draft, version)
            if stored.confirmed is not None:
                # A retry returns the original result; the portal would answer the same way.
                return stored.confirmed.model_copy(update={"replayed": True}, deep=True)
            if not stored.draft.valid or stored.validation_hash is None:
                raise ValueError("This draft has validation errors. Fix them with update_bundle_draft before confirming.")

            spec = stored.draft.bundle
            try:
                created = await self._portal.create_bundle(token, spec.to_portal(), stored.validation_hash)
            except PortalError as error:
                raise self._after_refusal(token, draft_id, stored, spec, error) from error

            confirmed = ConfirmedBundle(
                draft_id=draft_id,
                version=version,
                environment=self._environment,
                product_id=int(created.bundle["product_id"]),
                name=str(created.bundle.get("name", "")),
                active=bool(created.bundle.get("active", False)),
                replayed=created.replayed,
                warnings=created.warnings,
                bundle=created.bundle,
                note=f"Saved in the {self._environment} portal as an inactive product. "
                "Staff must review it, activate it and assign it to accounts in the portal before it can be ordered.",
            )
            stored.confirmed = confirmed
            stored.draft = stored.draft.model_copy(update={"status": "CREATED", "next_step": "Created. Nothing more to do here."})
            return confirmed.model_copy(deep=True)

    # -- helpers

    def _after_refusal(self, token: str, draft_id: UUID, stored: _Stored, spec: BundleSpec, error: PortalError) -> Exception:
        """The portal refused the create. When that means the bundle is no longer what was reviewed, keep the new
        state as the next version so the old approval cannot be reused, and tell the model to ask again."""
        result = validation_from_refusal(error)
        if result is None:
            return error
        result = require_current_rules(result)
        version = stored.draft.version + 1
        self._remember(draft_id, self._view(draft_id, version, spec, result, duplicates=stored.draft.duplicates), stored.owner, result)
        what = "changed since it was reviewed" if result.valid else "no longer passes validation"
        return ValueError(
            f"The bundle {what}; nothing was created. The draft is now version {version}. "
            "Show the user the updated draft and ask for approval of the new version."
        )

    def _view(self, draft_id: UUID, version: int, spec: BundleSpec, result: ValidationResult, duplicates=None) -> BundleDraft:
        result = require_current_rules(result)
        valid = result.valid and result.validation_hash is not None
        next_step = (
            f"Show the user the summary and warnings. Only after they explicitly approve version {version}, call confirm_bundle with it."
            if valid
            else f"Show the user the errors. Fix them with update_bundle_draft using version {version}."
        )
        return BundleDraft(
            draft_id=draft_id, version=version, environment=self._environment, bundle=spec, valid=valid,
            errors=result.errors, warnings=result.warnings,
            duplicates=result.duplicates if duplicates is None else duplicates,
            summary=result.summary, next_step=next_step,
        )

    def _remember(self, draft_id: UUID, draft: BundleDraft, owner: str, result: ValidationResult) -> None:
        self._drafts[draft_id] = _Stored(draft=draft, owner=owner, validation_hash=result.validation_hash if draft.valid else None)
        while len(self._drafts) > MAX_DRAFTS:
            oldest = next(iter(self._drafts))
            del self._drafts[oldest]
            self._locks.pop(oldest, None)

    def _lock(self, draft_id: UUID) -> asyncio.Lock:
        return self._locks.setdefault(draft_id, asyncio.Lock())

    def _get(self, owner: str, draft_id: UUID) -> _Stored:
        stored = self._drafts.get(draft_id)
        # Someone else's draft looks the same as a missing one.
        if stored is None or stored.owner != owner:
            raise ValueError("Draft not found. Create a new draft.")
        return stored

    @staticmethod
    def _owner(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def _check_version(draft: BundleDraft, version: int) -> None:
        if version != draft.version:
            raise ValueError(f"Draft version mismatch. Retrieve and review version {draft.version}.")
