from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.datadog.constants import MAX_QUERY_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def dd_describe_log_fields(
    query: Annotated[str, Field(min_length=1, max_length=MAX_QUERY_CHARS)] = "*",
    hours: Annotated[int, Field(ge=1, le=168)] = 1,
) -> dict:
    """Discover the real field names on recent Datadog logs, ready to paste into
    a search: attributes with their `@` (`@http.status_code`), reserved fields
    (`service`, `status`) and tag keys (`env`) without. Run this before
    `dd_search_logs`: a guessed attribute name silently matches nothing.
    Sampled from the newest logs matching `query`, so pass e.g.
    `service:checkout` to see one service's fields. Highlights likely
    trace/correlation identifiers separately."""
    return await get_container().datadog_service.describe_log_fields(query, hours)
