from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
def cw_filter_events(
    log_group: Annotated[str, Field(min_length=1, max_length=512)],
    pattern: Annotated[str, Field(max_length=1024)],
    minutes: Annotated[int, Field(ge=1, le=10_080)] = 30,
) -> dict:
    """Filter raw log events by pattern over the last `minutes`. Cheaper than Insights
    for simple greps."""
    return get_container().cloudwatch_logs_service.filter_events(log_group, pattern, minutes)
