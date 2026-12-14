from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.database.constants import MAX_SQL_CHARS


@mcp.tool(annotations={"readOnlyHint": True})
async def db_explain_query(sql: Annotated[str, Field(min_length=1, max_length=MAX_SQL_CHARS)]) -> dict:
    """Run EXPLAIN (FORMAT JSON) on a validated SELECT. Run before expensive queries."""
    return await get_container().database_service.explain_query(sql)
