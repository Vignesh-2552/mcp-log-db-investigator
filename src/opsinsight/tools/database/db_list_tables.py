from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
async def db_list_tables(schema: Annotated[str | None, Field(min_length=1, max_length=128)] = None) -> dict:
    """List tables with row estimates and comments. Cached ~10 min."""
    return await get_container().database_service.list_tables(schema)
