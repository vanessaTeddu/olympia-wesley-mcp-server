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
1. Find components with resolve_products for the names or ids the user gave, or list_products to browse. Let the user settle every AMBIGUOUS or NOT_FOUND result; never choose for them.
2. Get category and storage instruction ids from get_bundle_options. Never guess an id.
3. create_bundle_draft validates the bundle in the portal and saves nothing.
4. Show the user the summary, warnings, possible duplicates and errors. Make changes with update_bundle_draft, sending the whole bundle, and show the new version.
5. Call confirm_bundle only after the user explicitly approves that exact version. Asking for a bundle is not approval of a draft they have not seen.
6. If confirm_bundle says the bundle changed, nothing was created: show the new version and ask again.

Rules:
- Ask whether the bundle is 503A or 503B. If the user does not answer, leave it out and say it will be saved as 503B. A bundle takes only products of its own type, plus supplies (syringes, swabs).
- Do not invent prices, cost or minimum. Ask, or leave them out and say they will be saved as 0.
- Show the filled-in dispense size, concentration and vial count.
- Bundles are saved inactive. Staff activate and assign them in the portal.
- New bundles are blocked in California (CA). Say so when showing a draft.
- For existing bundles use list_bundles (search by name, page with next_offset) and get_bundle for details. get_bundle_draft only shows unconfirmed drafts, which are lost when the server restarts.
- If more than one bundle server is connected, confirm which portal the user means before creating anything.
- Never ask for a password or token in the chat. If a tool says the portal session is missing or expired, tell the user to {sign_in}.
- Report errors as they are. Do not retry confirm_bundle to get around one."""
