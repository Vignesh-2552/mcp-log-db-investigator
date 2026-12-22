from typing import Annotated, Literal

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.datadog.constants import MAX_QUERY_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def dd_search_spans(
    query: Annotated[str, Field(min_length=1, max_length=MAX_QUERY_CHARS)],
    start: Annotated[str | None, Field(max_length=64)] = None,
    end: Annotated[str | None, Field(max_length=64)] = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
    order: Literal["newest", "oldest"] = "newest",
) -> dict:
    """Search Datadog APM spans, e.g. `service:checkout status:error` or
    `trace_id:<id>` for every span of one trace. Reserved fields (service, env,
    resource_name, operation_name, status, trace_id, span_id, type) take no
    `@`; span attributes do (`@http.status_code:500`). `start`/`end` are
    ISO 8601 (default: the last 24h). Each row includes `duration_ms`; use it
    with `resource_name` to find where a slow request spent its time. Only
    spans Datadog retained are searchable, so a missing span is not proof the
    call never happened."""
    return await get_container().datadog_service.search_spans(query, start, end, limit, order)
