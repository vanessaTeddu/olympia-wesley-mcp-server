"""What the model is told on connecting, built for one person: only the parts about tools they have.

IRIS Chat adds this text to the conversation, so someone without portal tools must get none of it.
"""

from collections.abc import Iterable

from portal_mcp.access import BUNDLES, BUNDLES_CREATE, COMMISSION, REPORTS

_BUNDLE_LOOKUP = """Bundles and products: list_products and resolve_products look up the catalog; list_bundles (page with next_offset) and get_bundle show existing bundles."""

_BUNDLE_CREATE = """Creating a bundle:
1. Find components with resolve_products or list_products. The user settles every AMBIGUOUS or NOT_FOUND result.
2. Get category and storage instruction ids from get_bundle_options. Never guess an id.
3. create_bundle_draft validates in the portal and saves nothing.
4. Show the summary, warnings, duplicates and errors, and the filled-in dispense size, concentration and vial count. Change it with update_bundle_draft (send the whole bundle).
5. Call confirm_bundle only after the user explicitly approves that exact version. Asking for a bundle is not approval.
6. If confirm_bundle says it changed, nothing was created: show the new version, ask again. Never retry it to get around an error.
- Ask whether it is 503A or 503B. If not answered, leave it out and say it saves as 503B. Only products of its own type, plus supplies.
- Never invent prices, cost or minimum. Ask, or leave them out and say they save as 0.
- Bundles save inactive; staff activate them. New bundles are blocked in California (CA): say so when showing a draft.
- get_bundle_draft shows only unconfirmed drafts, lost when the server restarts."""

_REPORTS = """Reports: list_resellers finds the reseller (the user picks if unclear). get_commission_report gives totals and an Excel link. If it includes promo, tell the user the promo total, the total after promo, and how many orders are estimated (approximate)."""

_COMMISSION = """Commission:
1. Find the reseller with list_resellers (the user picks if unclear). Before calculate_commission, call get_commission_rules, show the saved rules and the always-excluded categories, and ask: apply as saved, change for this run only, or change and save.
2. As saved: run calculate_commission with the saved version. This run only: use the rates the user gave. Never guess a rate.
3. Change and save: show the new rules, call propose_commission_rules only after a yes, and give the user the approval link. Nothing is saved until an admin approves it there; check get_commission_rules before saying it is.
4. If calculate_commission says the rules changed, nothing ran: show the current rules and ask again.
5. Show matched products and warnings. Commission does not deduct promo codes yet."""


def instructions_for(environment: str, groups: Iterable[str]) -> str | None:
    """The instructions for someone with these tool groups. None when they have no portal tools."""
    held = set(groups)
    parts = []
    if held & {BUNDLES, BUNDLES_CREATE}:
        parts.append(_BUNDLE_LOOKUP)
    if BUNDLES_CREATE in held:
        parts.append(_BUNDLE_CREATE)
    if REPORTS in held:
        parts.append(_REPORTS)
    if COMMISSION in held:
        parts.append(_COMMISSION)
    if not parts:
        return None
    where = (
        "the PRODUCTION portal. Everything here is real." if environment == "production"
        else f"the {environment.upper()} portal, a test environment."
    )
    return "\n\n".join([
        f"These tools work on {where} Everything you read or create is in that portal only.",
        *parts,
        "Never ask for a password or token in the chat. Excel and approval links open in the portal, where the user "
        "signs in as usual. Report errors as they are.",
    ])
