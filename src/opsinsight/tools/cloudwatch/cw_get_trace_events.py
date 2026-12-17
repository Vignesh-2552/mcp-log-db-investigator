from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
def cw_get_trace_events(
    log_group: Annotated[str, Field(min_length=1, max_length=512)],
    field: Annotated[str, Field(min_length=1, max_length=256)],
    value: Annotated[str, Field(min_length=1, max_length=512)],
    start: Annotated[str, Field(max_length=64)],
    end: Annotated[str, Field(max_length=64)],
    limit: Annotated[int, Field(ge=1, le=10_000)] = 200,
    include_ptr: bool = False,
) -> dict:
    """Pull every log line in `log_group` where `field` equals `value`, sorted
    chronologically — replaces manually re-running multiple Insights queries to
    reconstruct a trace by hand. Discover `field` via
    cw_describe_log_fields's per-shape `correlation_id_candidates` hint.
    CloudWatch-only: does not fan out to the database or New Relic."""
    return get_container().cloudwatch_logs_service.get_trace_events(
        log_group, field, value, start, end, limit, include_ptr
    )
