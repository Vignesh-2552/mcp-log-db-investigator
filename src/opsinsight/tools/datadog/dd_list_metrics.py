from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
async def dd_list_metrics(
    contains: Annotated[str | None, Field(max_length=200)] = None,
    hours: Annotated[int, Field(ge=1, le=168)] = 24,
) -> dict:
    """List Datadog metric names that reported data recently. Run this before
    `dd_run_metrics_query` instead of guessing a name. Accounts often have
    thousands, so pass `contains` (case-insensitive substring, e.g.
    "postgres" or "http.request") to narrow the list."""
    return await get_container().datadog_service.list_metrics(contains, hours)
