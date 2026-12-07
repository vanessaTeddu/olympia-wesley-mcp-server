"""Prompts: ready-made requests that a person picks from their client's menu (in Claude Code, a / command).

Tools are chosen by the model; prompts are chosen by the user. A prompt only fills in the chat with a
consistent, complete request. The work is still done through the tools, with all their checks.
"""

from typing import Annotated, Any

from pydantic import Field


def _arg(description: str) -> Any:
    """An optional prompt argument. Clients show the description next to the field; all values arrive as text."""
    return Annotated[str, Field(max_length=500, description=description)]


# Every field create_bundle_draft takes (BundleSpec), in the order a person thinks about them.
# (argument, label in the request, hint shown in the client's form)
BUNDLE_FIELDS = (
    ("title", "Bundle name", "Required. The name of the new bundle, e.g. Recovery kit."),
    ("products", "Products and quantities", "Required. Each product with a whole-number quantity, e.g. 2x Zinc 50mg, 1x B12 1000mcg."),
    ("category", "Category", "Required. The category name, e.g. IV Kits."),
    ("compounding_type", "503A or 503B", "503A or 503B. Saved as 503B if left out. Products must be the same type; supplies are always allowed."),
    ("sell", "Price", "The selling price, e.g. 100. Saved as 0 if left out."),
    ("cost", "Cost", "The cost, e.g. 20. Saved as 0 if left out."),
    ("minimum", "Minimum price", "The minimum price, e.g. 70. Saved as 0 if left out; never worked out automatically."),
    ("dispense_size", "Dispense size", "Free text. Filled from the products if left out."),
    ("concentration", "Concentration", "Free text. Filled from the products if left out."),
    ("vial_count", "Vial count", "Whole number of vials that ship, 0 to 100. Counted from the products if left out."),
    ("storage_instruction", "Storage instruction", "The storage instruction name. Needed when any product ships cold."),
)

NewBundleArgs = {name: _arg(hint) for name, _, hint in BUNDLE_FIELDS}


def new_bundle_request(environment: str, values: dict[str, str]) -> str:
    """The request new_bundle puts in the chat, listing every bundle field with what the person gave so far."""
    given = "\n".join(
        f"- {label}: {values.get(name, '').strip() or '(not given)'}" for name, label, _ in BUNDLE_FIELDS
    )
    return f"""I want to create a new product bundle in the {environment.upper()} portal.

What I have so far:
{given}

Please:
1. Look up each product. If a match is ambiguous or not found, show me the options and let me choose. Every product needs a whole-number quantity; ask me for any that is missing.
2. Match the category and storage instruction names to their ids with get_bundle_options. If a name matches more than one or none, show me the options.
3. Before drafting, ask me for everything still missing in one message. The bundle name, the category and at least one product with its quantity are required. Ask me whether it is 503A or 503B; if I do not answer, leave it out and tell me it will be saved as 503B. Every product must be that same type unless it is a supply; tell me about any that is not. For price, cost and minimum price, ask me; anything I leave out is saved as 0. Do not ask for dispense size, concentration or vial count: the portal fills them from the products unless I give values. If any product ships cold, ask me for a storage instruction.
4. Create a draft and show me its summary, warnings, possible duplicates and errors.
5. Do not create the bundle until I approve the exact draft version you showed me."""


def add_prompts(server: Any, environment: str) -> None:
    portal = f"{environment.upper()} portal"

    @server.prompt(title="Create a new bundle")
    def new_bundle(
        title: NewBundleArgs["title"] = "",
        products: NewBundleArgs["products"] = "",
        category: NewBundleArgs["category"] = "",
        compounding_type: NewBundleArgs["compounding_type"] = "",
        sell: NewBundleArgs["sell"] = "",
        cost: NewBundleArgs["cost"] = "",
        minimum: NewBundleArgs["minimum"] = "",
        dispense_size: NewBundleArgs["dispense_size"] = "",
        concentration: NewBundleArgs["concentration"] = "",
        vial_count: NewBundleArgs["vial_count"] = "",
        storage_instruction: NewBundleArgs["storage_instruction"] = "",
    ) -> str:
        """Start a guided bundle with every field a draft needs. Fill in what you know; Claude asks for the rest, shows a draft, and creates nothing without your approval."""
        return new_bundle_request(environment, {
            "title": title, "products": products, "category": category, "compounding_type": compounding_type,
            "sell": sell, "cost": cost,
            "minimum": minimum, "dispense_size": dispense_size, "concentration": concentration,
            "vial_count": vial_count, "storage_instruction": storage_instruction,
        })

    @server.prompt(title="Review inactive bundles")
    def review_inactive_bundles(
        name_contains: _arg("Optional. Only bundles whose name contains this text.") = "",
    ) -> str:
        """List the bundles waiting for staff review (saved inactive), newest first. Reads only."""
        narrowed = f" whose name contains \"{name_contains.strip()}\"" if name_contains.strip() else ""
        return f"""List all inactive bundles in the {portal}{narrowed}, newest first, fetching every page.

For each one, show the name, product id and number of components, and give the total count.
Then ask me which ones I want to see in detail. Do not create or change anything."""
