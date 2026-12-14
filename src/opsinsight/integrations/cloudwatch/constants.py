import re

# Poll with backoff, capped at the caller's max_wait_s.
BACKOFF_SCHEDULE: tuple[float, ...] = (0.5, 1, 2, 4, 8, 8, 8, 8, 8, 8, 8, 8)

# Logs Insights query statuses considered "still running" — the single source
# of truth for both the polling loop and any caller that needs to check status.
RUNNING_STATUSES = frozenset({"Running", "Scheduled"})

TRACE_FIELD_RE = re.compile(r"^[A-Za-z_@][A-Za-z0-9_.]*$")

# `SOURCE logGroups(...)` as the query's first command (optionally after
# comment lines) chooses log groups from inside the query text.
SOURCE_COMMAND_RE = re.compile(r"^(?:\s*#[^\n]*\n)*\s*SOURCE\b", re.IGNORECASE)

# AWS's own Logs Insights query-string limit.
MAX_INSIGHTS_QUERY_CHARS = 10_000

# Hard cap on `limit` passed to filter_log_events, not caller-configurable.
FILTER_EVENTS_CAP = 1000

# filter_log_events can return an empty page with a nextToken (it scans
# streams in chunks), so pages are followed up to this many calls.
FILTER_EVENTS_MAX_PAGES = 10

# Back-solving a suggested retry window targets this fraction of the byte
# ceiling, not 100% of it.
BYTES_SCANNED_SAFETY_MARGIN = 0.8


# Cap on the one example event describe_log_fields returns per shape.
EXAMPLE_EVENT_MAX_BYTES = 4096
