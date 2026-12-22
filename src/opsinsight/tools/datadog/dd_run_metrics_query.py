from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.datadog.constants import MAX_QUERY_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def dd_run_metrics_query(
    query: Annotated[str, Field(min_length=1, max_length=MAX_QUERY_CHARS)],
    start: Annotated[str | None, Field(max_length=64)] = None,
    end: Annotated[str | None, Field(max_length=64)] = None,
) -> dict:
    """Run a Datadog metrics query, e.g.
    `avg:system.cpu.user{service:checkout} by {host}`, and get each series'
    min/max/avg and `[timestamp, value]` points. `start`/`end` are ISO 8601
    (default: the last 24h). Find metric names with `dd_list_metrics`. Datadog
    widens the interval between points as the window grows, so narrow the
    window to see short spikes."""
    return await get_container().datadog_service.run_metrics_query(query, start, end)
