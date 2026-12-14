from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.newrelic.constants import MAX_NRQL_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def nr_run_nrql_query(
    query: Annotated[str, Field(min_length=1, max_length=MAX_NRQL_CHARS)],
    limit: Annotated[int, Field(ge=1, le=2000)] = 100,
) -> dict:
    """Run a read-only NRQL query against New Relic (Log/Metric/event data).
    Only SELECT queries are permitted; LIMIT is enforced/clamped server-side."""
    return await get_container().newrelic_service.run_nrql_query(query, limit)
