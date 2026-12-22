from typing import Annotated, Literal

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.datadog.constants import MAX_QUERY_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def dd_search_logs(
    query: Annotated[str, Field(min_length=1, max_length=MAX_QUERY_CHARS)],
    start: Annotated[str | None, Field(max_length=64)] = None,
    end: Annotated[str | None, Field(max_length=64)] = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
    order: Literal["newest", "oldest"] = "newest",
) -> dict:
    """Search Datadog logs with Datadog search syntax, e.g.
    `service:checkout status:error @http.status_code:>=500`. Log attributes
    take an `@` prefix; reserved fields (service, status, host) and tags (env)
    do not. Quote values containing special characters:
    `@order.id:"ab:12"`. Combine with AND / OR / `-` (exclude). Do not put a
    time range in the query: use `start`/`end` (ISO 8601, default the last
    24h). Run `dd_describe_log_fields` first to get real field names. Check
    `meta.partial` and `meta.truncated` before treating results as complete."""
    return await get_container().datadog_service.search_logs(query, start, end, limit, order)
