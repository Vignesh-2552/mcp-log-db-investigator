from typing import Annotated, Literal

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
async def trace_request(
    value: Annotated[str, Field(min_length=1, max_length=512)],
    start: Annotated[str | None, Field(max_length=64)] = None,
    end: Annotated[str | None, Field(max_length=64)] = None,
    sources: list[Literal["cloudwatch", "newrelic", "datadog", "db"]] | None = None,
    cw_log_groups: Annotated[list[str] | None, Field(max_length=50)] = None,
    cw_field: Annotated[str | None, Field(max_length=256)] = None,
    nr_event_type: Annotated[str | None, Field(max_length=256)] = None,
    nr_field: Annotated[str | None, Field(max_length=256)] = None,
    dd_field: Annotated[str | None, Field(max_length=256)] = None,
    db_id_type: Annotated[str | None, Field(max_length=128)] = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 200,
) -> dict:
    """Follow one identifier (request id, order id, email, ...) across CloudWatch,
    New Relic, Datadog logs and the database at once and get back ONE merged
    timeline, sorted oldest first, each event tagged with its `source` and `origin`.

    Use this first when a ticket gives you an identifier; fall back to the
    per-source tools to dig deeper. `start`/`end` are ISO 8601 (default: the
    last 24h). Field names default to server config (TRACE_CW_FIELD,
    TRACE_NR_FIELD, TRACE_DD_FIELD, TRACE_DB_ID_TYPE); if a source returns nothing, check the
    right field name with cw_describe_log_fields / nr_describe_log_fields /
    dd_describe_log_fields / db_describe_table and pass it here. The DB is only searched when
    `db_id_type` (a column name such as "order_id") is given or configured, and
    DB rows are NOT filtered by the time window (see each event's `in_window`).
    When `limit` cuts the result, in-window events are kept before DB rows
    outside the window.

    One source failing does not fail the call: read `data.sources` for each
    source's status, executed query and error. Cite event timestamps and row
    counts from the result rather than inferring them."""
    return await get_container().trace_service.trace_request(
        value,
        start=start,
        end=end,
        sources=list(sources) if sources else None,
        cw_log_groups=cw_log_groups,
        cw_field=cw_field,
        nr_event_type=nr_event_type,
        nr_field=nr_field,
        dd_field=dd_field,
        db_id_type=db_id_type,
        limit=limit,
    )
