"""Resources: read-only documents a person or their client attaches to the chat (in Claude Code, an @ mention).

Tools are called by the model in the middle of a task; resources are picked by the person or the app as
background to read. Neither resource here changes anything in the portal.

- bundles://guide is fixed text, so it needs no sign-in and no portal call.
- bundles://bundle/{product_id} reads one bundle from the portal as the signed-in person. It is a template
  (it has a {placeholder}) because only templates receive the request context that identifies the person.
"""

from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ResourceError
from pydantic import Field

from portal.client import BundleDetail, PortalAuthError, PortalClient, PortalError


def bundle_guide(environment: str) -> str:
    return f"""# How product bundles work ({environment.upper()} portal)

A bundle is a product made of other catalog products (its components), each with a whole-number quantity.

## From request to orderable product
1. **Draft.** The bundle is checked by the portal (a dry run) and kept as a draft on this server. Nothing is saved in the portal.
2. **Review.** You see the summary, warnings, possible duplicates and errors. Each change makes a new draft version.
3. **Approve and create.** Only the exact version you approved is created. If the bundle or catalog changed since you saw it, nothing is created and you review the new version.
4. **Inactive until staff act.** New bundles are saved inactive. Staff review, activate and assign them to accounts in the portal before they can be ordered.

Drafts live in this server's memory and are lost when it restarts. Created bundles are permanent records in the portal.

## Fields
| Field | Required | If left out |
| --- | --- | --- |
| Name | Yes | |
| Category | Yes | |
| 503A or 503B | No, but you are asked | 503B |
| Components and quantities | Yes, at least one | |
| Price, cost, minimum price | No | Saved as 0. The minimum is never worked out automatically. |
| Dispense size | No | Filled from the components: quantity, size and name of each |
| Concentration | No | Filled from the components: a numbered list of strengths |
| Vial count | No (0 to 100) | Total quantity of vials. Capsules and supplies count 0 |
| Storage instruction | Needed in practice when any component ships cold | None |

## What the portal checks
- A bundle may contain only products of its own type: no 503A products in a **503B** bundle and no 503B products in a **503A** bundle. Supplies (syringes, swabs and the like) are allowed in both.
- New bundles are blocked in **California (CA)**. The draft warns about it, and staff can change it in the portal.
- **Errors** must be fixed before the bundle can be created.
- **Warnings** do not block creation; read them before approving.
- **Possible duplicates** are existing bundles that look the same.
"""


def add_resources(server: Any, portal: PortalClient, environment: str, token_for: Callable[[Context], str]) -> None:
    @server.resource(
        "bundles://guide",
        title="How bundles work",
        description="The bundle lifecycle, required fields and their defaults, and what the portal checks.",
        mime_type="text/markdown",
    )
    def guide() -> str:
        return bundle_guide(environment)

    @server.resource(
        "bundles://bundle/{product_id}",
        title="Bundle details",
        description="One existing bundle from the portal: components and quantities, price, cost, category and status.",
        mime_type="application/json",
    )
    async def bundle(product_id: Annotated[int, Field(gt=0)], ctx: Context) -> str:
        try:
            raw = await portal.get_bundle(token_for(ctx), product_id)
        except PortalAuthError as error:
            raise ResourceError(f"Your {environment} portal session is missing, invalid or expired.") from error
        except PortalError as error:
            raise ResourceError(error.message) from error
        try:
            details = BundleDetail.model_validate(raw)
        except ValueError as error:
            raise ResourceError("The portal did not answer with a bundle.") from error
        return details.model_dump_json(indent=2)
