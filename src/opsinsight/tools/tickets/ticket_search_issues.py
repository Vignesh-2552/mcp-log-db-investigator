from typing import Annotated, Literal

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container
from opsinsight.integrations.tickets.guardrail import MAX_JQL_CHARS, MAX_QUERY_CHARS


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def ticket_search_issues(
    query: Annotated[str | None, Field(max_length=MAX_QUERY_CHARS)] = None,
    provider: Literal["linear", "jira"] | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    jql: Annotated[str | None, Field(max_length=MAX_JQL_CHARS)] = None,
) -> dict:
    """Find Linear or Jira tickets when you don't have the id: pass a few words from
    the title or description in `query` (plain text, max 200 characters). For Jira
    only, pass a JQL filter in `jql` instead (e.g. `project = SUP AND status = "In
    Progress"`); results are ordered newest-updated first unless the JQL orders them.
    Returns key, title, status, assignee, url and updated time per ticket; call
    `ticket_get_issue` for the full description. `limit` is clamped server-side
    (`meta.limit_clamped`). Read-only."""
    return await get_container().ticket_service.search_tickets(query, provider, limit, jql)
