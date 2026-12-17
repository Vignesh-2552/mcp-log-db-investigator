from typing import Annotated

from pydantic import Field

from opsinsight.core.app import mcp
from opsinsight.core.container import get_container


@mcp.tool(annotations={"readOnlyHint": True})
def cw_list_log_groups(prefix: Annotated[str | None, Field(max_length=512)] = None) -> dict:
    """List log groups (name, retention, stored bytes), filtered to the allowlist."""
    return get_container().cloudwatch_logs_service.list_log_groups(prefix)
