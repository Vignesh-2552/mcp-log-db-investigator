from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
def cw_get_metric_stats(
    namespace: Annotated[str, Field(min_length=1, max_length=256)],
    metric: Annotated[str, Field(min_length=1, max_length=256)],
    dimensions: dict[str, str],
    period: Annotated[int, Field(ge=1, le=86_400)],
    start: Annotated[str, Field(min_length=1, max_length=64)],
    end: Annotated[str, Field(min_length=1, max_length=64)],
) -> dict:
    """Get metric datapoints (avg/sum/min/max/sample_count) for correlating error spikes
    with infra metrics like CPU/latency."""
    return get_container().cloudwatch_metrics_service.get_metric_stats(
        namespace, metric, dimensions, period, start, end
    )
