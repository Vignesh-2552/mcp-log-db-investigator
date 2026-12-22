"""Datadog input validation. Pure functions, no I/O.

Log/span search syntax and metrics queries can only read: writes go through
other endpoints, which the client never calls. So there is deliberately no
keyword blocklist (searching logs for "delete" is legitimate). What is checked
is size, control characters, and that trace lookups can't break out of their
quoted value. Time windows are separate arguments, capped by `clamp_window`."""

from opsinsight.core.errors import DatadogGuardrailError
from opsinsight.integrations.datadog.constants import (
    CONTROL_CHAR_RE,
    MAX_QUERY_CHARS,
    SEARCH_FIELD_RE,
)


def validate_query(query: str, empty_hint: str) -> str:
    """Returns the stripped query. `empty_hint` tells the model what to send instead of nothing."""
    stripped = query.strip()
    if not stripped:
        raise DatadogGuardrailError(rule="empty_query", message="query must not be empty.", detail=empty_hint)
    if len(stripped) > MAX_QUERY_CHARS:
        raise DatadogGuardrailError(
            rule="query_too_long",
            message=f"query is {len(stripped)} characters; the maximum is {MAX_QUERY_CHARS}.",
        )
    if CONTROL_CHAR_RE.search(stripped):
        raise DatadogGuardrailError(
            rule="invalid_query",
            message="query must be a single line without control characters.",
            detail="Replace newlines and tabs with spaces.",
        )
    return stripped


def build_field_query(field: str, value: str) -> str:
    """`field:"value"` in search syntax, with `value` escaped inside the quotes."""
    if not SEARCH_FIELD_RE.fullmatch(field):
        raise DatadogGuardrailError(
            rule="invalid_field_name",
            message="field must be a Datadog search field (letters, digits, underscore, dot, hyphen).",
            detail=f"Got: {field!r}. Prefix log attributes with @ (e.g. @requestId); reserved fields and "
            "tags take no @ (e.g. service, trace_id). For other names, use dd_search_logs.",
        )
    if not value.strip():
        raise DatadogGuardrailError(rule="invalid_trace_value", message="value must not be empty.")
    if CONTROL_CHAR_RE.search(value):
        raise DatadogGuardrailError(
            rule="invalid_trace_value", message="value must not contain newlines or control characters."
        )
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{field}:"{escaped}"'
