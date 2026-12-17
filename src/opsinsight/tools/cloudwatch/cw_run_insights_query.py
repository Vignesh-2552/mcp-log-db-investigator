from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.cloudwatch.constants import MAX_INSIGHTS_QUERY_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
def cw_run_insights_query(
    log_groups: Annotated[list[str], Field(min_length=1, max_length=50)],
    query: Annotated[str, Field(min_length=1, max_length=MAX_INSIGHTS_QUERY_CHARS)],
    start: Annotated[str, Field(max_length=64)],
    end: Annotated[str, Field(max_length=64)],
    limit: Annotated[int, Field(ge=1, le=10_000)] = 100,
    include_ptr: bool = False,
) -> dict:
    """Run a CloudWatch Logs Insights query and wait for results (StartQuery -> poll ->
    GetQueryResults). Logs bytes scanned on every call so cost stays visible.

    `limit` is the authoritative row cap sent to AWS's StartQuery API — set
    it directly (e.g. limit=10 for "last 10 logs") rather than relying on a
    `| limit N` clause inside `query`, which does not reliably cap the
    result count on its own.

    AWS's opaque `@ptr` row pointer (~300 chars, no consumer for it in this
    server today) is stripped from every row by default; pass
    include_ptr=True to keep it."""
    return get_container().cloudwatch_logs_service.run_insights_query(
        log_groups, query, start, end, limit, include_ptr
    )
