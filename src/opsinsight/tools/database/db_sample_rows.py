from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
async def db_sample_rows(
    table: Annotated[str, Field(min_length=1, max_length=256)],
    limit: Annotated[int, Field(ge=1, le=500)] = 5,
) -> dict:
    """Return sample rows from a table (PII-masked) to learn value formats, e.g. status enums.

    `limit` must be 1-500; values outside that range are rejected by schema validation, not clamped.
    Credential and session system tables (pg_shadow, pg_stat_activity, ...) are refused."""
    return await get_container().database_service.sample_rows(table, limit)
