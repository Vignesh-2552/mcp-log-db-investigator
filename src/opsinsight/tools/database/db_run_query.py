from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.database.constants import MAX_SQL_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def db_run_query(
    sql: Annotated[str, Field(min_length=1, max_length=MAX_SQL_CHARS)],
    limit: Annotated[int, Field(ge=1, le=500)] = 200,
) -> dict:
    """Run a read-only SELECT against the replica. Returns rows, columns, row count, and elapsed ms.

    `limit` must be 1-500; values outside that range are rejected by schema validation, not clamped.

    An empty result is not proof a record does not exist: the replica can lag the primary.
    """
    return await get_container().database_service.run_query(sql, limit)
