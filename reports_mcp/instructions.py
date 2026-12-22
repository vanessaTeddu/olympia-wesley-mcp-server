"""The server instructions for the reports server: what the model is told once, when it connects, about how to use
the report tools together.

Each tool's own docstring says how to call that tool. These instructions cover what no single tool can: the order
of the workflow, the approval rule, and what to do when something goes wrong. The code still enforces every rule
that matters (the portal checks every rate and the saved version); this text keeps the model from needing to hit
those checks.

Keep it short and under MAX_LENGTH: some clients cut long instructions off.
"""

MAX_LENGTH = 2000


def server_instructions(environment: str, oauth: bool) -> str:
    """The instructions for a server working on one portal environment."""
    if environment == "production":
        where = "the PRODUCTION portal. Reports here use real data."
    else:
        where = f"the {environment.upper()} portal, a test environment."
    sign_in = "reconnect the connector to sign in again" if oauth else "log in to the portal again for a new token"
    return f"""This server works on {where} Reports and commissions come from that portal only.

Reports: list_resellers finds the reseller (the user picks if unclear). get_commission_report gives totals and an Excel link. If it includes promo, tell the user the promo total, the total after promo, and how many orders are estimated (approximate).

Commission:
1. Before calculate_commission, call get_commission_rules, show the saved rules and the always-excluded categories, and ask: apply as saved, change for this run only, or change and save.
2. As saved: run calculate_commission with the saved version. This run only: use the rates the user gave. Never guess a rate.
3. Change and save: show the new rules, call propose_commission_rules only after a yes, and give the user the approval link. Nothing is saved until an admin approves it there; check get_commission_rules before saying it is.
4. If calculate_commission says the rules changed, nothing ran: show the current rules and ask again.
5. Show matched products and warnings. Commission does not deduct promo codes yet.

Never ask for a password or token in the chat. If the portal session is missing or expired, tell the user to {sign_in}.
Report errors as they are."""
