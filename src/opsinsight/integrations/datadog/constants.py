import re

LOGS_SEARCH_PATH = "/api/v2/logs/events/search"
SPANS_SEARCH_PATH = "/api/v2/spans/events/search"
METRICS_QUERY_PATH = "/api/v1/query"
METRICS_LIST_PATH = "/api/v1/metrics"

HTTP_TIMEOUT_S = 30.0

# Permission each endpoint needs on the application key, named in 401/403 errors.
LOGS_PERMISSION = "logs_read_data"
SPANS_PERMISSION = "apm_read"
METRICS_QUERY_PERMISSION = "timeseries_query"
METRICS_LIST_PERMISSION = "metrics_read"

MAX_QUERY_CHARS = 10_000

# Newlines and other control characters never belong in a one-line search query.
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

# A field in search syntax: `@requestId`, `@http.request_id` (attributes) or
# `service`, `trace_id` (reserved fields and tags, no `@`). `-` is fine after
# the first character (`@http.headers.x-request-id`); leading, it means "exclude".
SEARCH_FIELD_RE = re.compile(r"@?[A-Za-z_][A-Za-z0-9_.-]*")

# Tracer-generated ids: 64-bit decimal, or 64/128-bit hex.
SPAN_ID_RE = re.compile(r"[0-9]{1,20}|[0-9a-fA-F]{16}|[0-9a-fA-F]{32}")
SPAN_ID_FIELDS = ("trace_id", "span_id", "parent_id")

# Longest single string (message, attribute) kept in a log/span row.
MAX_STRING_BYTES = 16_384

# dd_describe_log_fields: logs sampled, and most field names returned.
DESCRIBE_SAMPLE_SIZE = 100
MAX_DESCRIBED_FIELDS = 500
