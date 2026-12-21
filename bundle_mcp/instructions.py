"""The server instructions: what the model is told once, when it connects, about how to use the tools together.

Each tool's own docstring says how to call that tool. These instructions cover what no single tool can: the
order of the workflow, the approval rule, and what to do when something goes wrong. The code still enforces
every rule that matters (confirm needs the reviewed version, the portal validates again); this text keeps the
model from needing to hit those checks.

Keep it short and under MAX_LENGTH: some clients cut long instructions off.
"""

MAX_LENGTH = 2000


def server_instructions(environment: str, oauth: bool) -> str:
    """The instructions for a server working on one portal environment."""
    if environment == "production":
        where = "the PRODUCTION portal. Bundles created here are real products."
    else:
        where = f"the {environment.upper()} portal, a test environment."
    sign_in = "reconnect the connector to sign in again" if oauth else "log in to the portal again for a new token"
    return f"""This server works on {where} Everything you read or create is in that portal only.

Creating a bundle:
1. Find components with resolve_products or list_products. The user settles every AMBIGUOUS or NOT_FOUND result.
2. Get category and storage instruction ids from get_bundle_options. Never guess an id.
3. create_bundle_draft validates in the portal and saves nothing.
4. Show the summary, warnings, duplicates and errors. Change it with update_bundle_draft (send the whole bundle).
5. Call confirm_bundle only after the user explicitly approves that exact version. Asking for a bundle is not approval.
6. If confirm_bundle says it changed, nothing was created: show the new version, ask again.

Rules:
- Ask whether it is 503A or 503B. If not answered, leave it out and say it saves as 503B. Only products of its own type, plus supplies.
- Never invent prices, cost or minimum. Ask, or leave them out and say they save as 0.
- Show the filled-in dispense size, concentration and vial count.
- Bundles save inactive; staff activate them.
- New bundles are blocked in California (CA). Say so when showing a draft.
- Existing bundles: list_bundles (page with next_offset), get_bundle. get_bundle_draft shows only unconfirmed drafts, lost on restart.
- With several bundle servers connected, confirm the portal first.
- Never ask for a password or token in the chat. If the portal session is missing or expired, tell the user to {sign_in}.
- Report errors as they are; never retry confirm_bundle to get around one.

Reports: list_resellers finds the reseller (user picks if unclear). get_commission_report gives an Excel link. Before calculate_commission call get_commission_rules, show them and ask: apply as saved, change for this run only, or change and save (save_commission_rules, only after a yes). Never guess a rate. Show matched products and warnings; promo codes are not deducted yet."""
