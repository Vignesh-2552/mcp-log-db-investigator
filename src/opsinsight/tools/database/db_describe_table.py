from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
async def db_describe_table(table: Annotated[str, Field(min_length=1, max_length=256)]) -> dict:
    """Describe a table's columns, types, nullability, PK/FK, and indexes.
    The main grounding tool for generating a query against unfamiliar schema.
    Credential/session catalogs (pg_shadow, pg_stat_activity, ...) are refused
    with rule `blocked_table`."""
    return await get_container().database_service.describe_table(table)
