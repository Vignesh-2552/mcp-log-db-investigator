import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from opsinsight.core.config import Settings
from opsinsight.core.errors import DatadogGuardrailError, ToolError
from opsinsight.core.field_heuristics import CORRELATION_ID_RE
from opsinsight.core.limits import fit_rows_to_budget, truncate_cell
from opsinsight.core.redaction import (
    is_sensitive_key,
    redact_log_event,
    redact_row,
    redact_text,
)
from opsinsight.core.response_cache import NULL_CACHE, ResponseCache, scope_fingerprint
from opsinsight.core.time_window import clamp_window
from opsinsight.integrations.datadog.client import DatadogClient
from opsinsight.integrations.datadog.constants import (
    DESCRIBE_SAMPLE_SIZE,
    LOGS_PERMISSION,
    MAX_DESCRIBED_FIELDS,
    MAX_STRING_BYTES,
    METRICS_LIST_PERMISSION,
    METRICS_QUERY_PERMISSION,
    SPAN_ID_FIELDS,
    SPAN_ID_RE,
    SPANS_PERMISSION,
)
from opsinsight.integrations.datadog.guardrail import build_field_query, validate_query
from opsinsight.integrations.datadog.models import (
    EventPage,
    EventSearchResult,
    LogFieldsResult,
    MetricListResult,
    MetricsQueryResult,
)
from opsinsight.service.base import BaseService
from opsinsight.service.ports import DatadogClientFactory

SortOrder = Literal["newest", "oldest"]

SEARCH_EMPTY_HINT = 'Use "*" to match everything, or e.g. `service:checkout status:error`.'
METRICS_EMPTY_HINT = "Use e.g. `avg:system.cpu.user{service:checkout} by {host}`."

TIMEOUT_NOTE = "Datadog timed out and returned partial results; narrow the window or query."
WARNINGS_NOTE = "Datadog returned warnings, so results may be incomplete; see meta.warnings."

# `{service:a,host:b}` groups inside a metrics expression.
TAG_GROUP_RE = re.compile(r"\{([^{}]*)\}")

RESERVED_LOG_FIELDS = ("host", "message", "service", "status")
SPAN_FIELDS = (
    "trace_id", "span_id", "parent_id", "service", "env", "host", "resource_name", "operation_name",
    "type", "status", "start_timestamp", "end_timestamp", "tags", "attributes", "custom",
)


def _attribute_names(value: dict[str, Any], prefix: str = "") -> Iterator[str]:
    """Dotted names of a log's nested attributes; a list or scalar is a leaf."""
    for key, item in value.items():
        name = f"{prefix}{key}"
        if isinstance(item, dict) and item:
            yield from _attribute_names(item, f"{name}.")
        else:
            yield name


def _leaf(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _mask_tag(tag: str) -> str:
    """`phone:12345` -> `phone:[REDACTED]`: a tag's key is inside the string,
    where key-based redaction can't see it."""
    key, sep, _ = tag.partition(":")
    return f"{key}:[REDACTED]" if sep and is_sensitive_key(_leaf(key.strip())) else tag


def _mask_tag_list(tags: str) -> str:
    return ",".join(map(_mask_tag, tags.split(",")))


def _partial_note(page: EventPage) -> str | None:
    """Why `page` may be incomplete, or None. Datadog can return partial
    results with status "done" plus warnings, not only on a timeout."""
    if page.status == "timeout":
        return TIMEOUT_NOTE
    return WARNINGS_NOTE if page.warnings else None


def _refine(raw: Any, redacted: Any) -> Any:
    """Adjusts `redact_row` output for Datadog's shapes, walking both copies:
    masks flat dotted keys (`usr.phone`) and PII used as a key (a map keyed by
    email), and restores tracer ids, about 1 in
    10 of which pass the card-number checksum and would break correlation."""
    if isinstance(raw, dict) and isinstance(redacted, dict):
        out = {}
        for key, value in redacted.items():
            leaf = _leaf(str(key))
            original = raw[key]
            name = base = redact_text(key) if isinstance(key, str) else key
            n = 1
            while name in out:  # two keys masked to the same text
                n += 1
                name = f"{base}_{n}"
            if leaf in SPAN_ID_FIELDS and SPAN_ID_RE.fullmatch(str(original)):
                out[name] = original
            elif original is not None and is_sensitive_key(leaf):
                out[name] = "[REDACTED]"
            else:
                out[name] = _refine(original, value)
        return out
    if isinstance(raw, list) and isinstance(redacted, list):
        return [_refine(a, b) for a, b in zip(raw, redacted, strict=True)]
    return redacted


def _truncate_strings(value: Any, max_bytes: int) -> Any:
    if isinstance(value, dict):
        return {k: _truncate_strings(v, max_bytes) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_strings(v, max_bytes) for v in value]
    return truncate_cell(value, max_bytes)


def _iso_from_ms(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def _duration_ms(start: Any, end: Any) -> float | None:
    try:
        delta = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return None
    return round(delta.total_seconds() * 1000, 3)


class DatadogService(BaseService):
    """Business logic for every Datadog-backed tool. The API client is built by
    a constructor-injected factory, so tests pass a fake."""

    def __init__(
        self,
        settings: Settings,
        client_factory: DatadogClientFactory = DatadogClient,
        cache: ResponseCache = NULL_CACHE,
    ) -> None:
        super().__init__(settings)
        self._client = client_factory(settings)
        # Metric and field-name inventories only; searches are never cached.
        self._cache = cache
        # Hashed by scope_fingerprint. The app key is included because its
        # permissions (and log restriction queries) decide what is visible.
        self._cache_scope = scope_fingerprint(
            "dd",
            settings.dd_site,
            settings.dd_api_key.get_secret_value() if settings.dd_api_key else None,
            settings.dd_app_key.get_secret_value() if settings.dd_app_key else None,
            settings.dd_max_rows,
            settings.pii_redaction,
        )

    # --- shared helpers -------------------------------------------------------

    def _httpx_error_response(self, e: httpx.HTTPError, permission: str) -> dict:
        if not isinstance(e, httpx.HTTPStatusError):
            # Type name only: httpx's "illegal header value" message echoes the key.
            return ToolError(
                rule="datadog_connection_error",
                message="Could not reach the Datadog API.",
                detail=f"{type(e).__name__} calling {self.settings.dd_api_url}.",
            ).to_response()
        status = e.response.status_code
        body = redact_text(e.response.text)[:500]
        if status in (401, 403):
            return ToolError(
                rule="auth_failed",
                message=f"Datadog rejected the request (HTTP {status}).",
                detail=f"Check DD_API_KEY, DD_APP_KEY and DD_SITE ({self.settings.dd_site}); the application "
                f"key needs the `{permission}` permission. Response: {body}",
            ).to_response()
        if status == 429:
            reset = e.response.headers.get("X-RateLimit-Reset")
            wait = f"Retry in {reset}s." if reset else "Retry later."
            return ToolError(
                rule="rate_limited", message="Datadog rate limit reached.", detail=wait
            ).to_response()
        return ToolError(
            rule="datadog_http_error", message=f"Datadog API returned HTTP {status}.", detail=body
        ).to_response()

    def _window(self, start: str | None, end: str | None) -> tuple[datetime, datetime]:
        settings = self.settings
        return clamp_window(
            start, end, settings.dd_default_window_hours, settings.dd_max_window_hours, DatadogGuardrailError
        )

    def _clamp_hours(self, hours: int) -> int:
        return max(1, min(hours, self.settings.dd_max_window_hours))

    @staticmethod
    def _warnings_meta(page: EventPage) -> dict[str, Any]:
        if not page.warnings:
            return {}
        return {"warnings": [redact_text(str(w.get("detail") or w.get("title") or w)) for w in page.warnings[:10]]}

    def _redact_event(self, row: dict[str, Any]) -> dict[str, Any]:
        if not self.settings.pii_redaction:
            return row
        redacted = _refine(row, redact_row(row, self.settings))
        if isinstance(redacted.get("tags"), list):
            redacted["tags"] = [_mask_tag(t) if isinstance(t, str) else t for t in redacted["tags"]]
        return redacted

    def _log_row(self, event: dict[str, Any]) -> dict[str, Any]:
        attrs = event.get("attributes") or {}
        row = {
            "timestamp": attrs.get("timestamp"),
            "status": attrs.get("status"),
            "service": attrs.get("service"),
            "host": attrs.get("host"),
            "message": attrs.get("message"),
            "tags": attrs.get("tags") or [],
            # Kept nested: redaction masks by key, which `usr.phone` would defeat.
            "attributes": attrs.get("attributes") or {},
        }
        return self._redact_event(row)

    def _span_row(self, event: dict[str, Any]) -> dict[str, Any]:
        attrs = event.get("attributes") or {}
        row = {k: attrs[k] for k in SPAN_FIELDS if attrs.get(k) is not None}
        row["duration_ms"] = _duration_ms(attrs.get("start_timestamp"), attrs.get("end_timestamp"))
        return self._redact_event(row)

    async def _search(
        self,
        search: Callable[[str, datetime, datetime, int, str], Awaitable[EventPage]],
        to_row: Callable[[dict[str, Any]], dict[str, Any]],
        permission: str,
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        order: SortOrder,
    ) -> dict:
        """Validate, run, redact, cap: shared by logs, spans and trace lookups."""
        settings = self.settings
        try:
            validated = validate_query(query, SEARCH_EMPTY_HINT)
            start_dt, end_dt = self._window(start, end)
            capped = max(1, min(limit, settings.dd_max_rows))
            page = await search(
                validated, start_dt, end_dt, capped, "timestamp" if order == "oldest" else "-timestamp"
            )
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e, permission)

        # Redact, then truncate, so a cut can't hide part of a secret. Without
        # the per-string cap one huge event would use up the whole budget.
        string_cap = min(MAX_STRING_BYTES, max(64, settings.dd_max_response_bytes // 4))
        redacted = [_truncate_strings(to_row(event), string_cap) for event in page.events]
        rows, over_budget, _ = fit_rows_to_budget(redacted, settings.dd_max_response_bytes)
        partial_note = _partial_note(page)
        partial = partial_note is not None
        notes = [partial_note] if partial_note else []
        if over_budget:
            notes.append(
                f"Response capped at {settings.dd_max_response_bytes} bytes: returned {len(rows)} of "
                f"{len(redacted)} matching events. "
                + ("Use a narrower window." if rows else "The first event alone is over the cap.")
            )
        if page.has_more:
            notes.append(f"More events match than the {len(redacted)} fetched; narrow the window or query.")
        if not redacted and not partial:
            notes.append(
                "No events matched. Check the field names with dd_describe_log_fields (attributes need an "
                "@ prefix and are case-sensitive) or widen the window."
            )
        result = EventSearchResult(
            executed_query=validated,
            window_start=start_dt.isoformat(),
            window_end=end_dt.isoformat(),
            rows=rows,
            row_count=len(rows),
            note=" ".join(notes) or None,
        )
        meta: dict[str, Any] = {
            "row_count": len(rows),
            "truncated": over_budget or page.has_more,
            "partial": partial,
        }
        return self.ok(result.to_dict(), meta | self._warnings_meta(page))

    # --- tools ----------------------------------------------------------------

    async def search_logs(
        self,
        query: str,
        start: str | None = None,
        end: str | None = None,
        limit: int = 100,
        order: SortOrder = "newest",
    ) -> dict:
        return await self._search(
            self._client.search_logs, self._log_row, LOGS_PERMISSION, query, start, end, limit, order
        )

    async def search_spans(
        self,
        query: str,
        start: str | None = None,
        end: str | None = None,
        limit: int = 100,
        order: SortOrder = "newest",
    ) -> dict:
        return await self._search(
            self._client.search_spans, self._span_row, SPANS_PERMISSION, query, start, end, limit, order
        )

    async def describe_log_fields(self, query: str = "*", hours: int = 1) -> dict:
        return await self._cache.acached(
            "dd.describe_log_fields", self._cache_scope, [query, hours], self.settings.cache_metadata_ttl_s,
            lambda: self._describe_log_fields(query, hours),
            # A timed-out sample would hide fields for the whole TTL.
            should_store=lambda r: r.get("ok") is True and not r["meta"]["partial"],
        )

    async def _describe_log_fields(self, query: str, hours: int) -> dict:
        window = self._clamp_hours(hours)
        end = datetime.now(UTC)
        try:
            validated = validate_query(query, SEARCH_EMPTY_HINT)
            page = await self._client.search_logs(
                validated, end - timedelta(hours=window), end, DESCRIBE_SAMPLE_SIZE, "-timestamp"
            )
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e, LOGS_PERMISSION)

        names: Counter[str] = Counter()
        tag_keys: set[str] = set()
        for event in page.events:
            attrs = event.get("attributes") or {}
            names.update(f for f in RESERVED_LOG_FIELDS if attrs.get(f))
            names.update(f"@{name}" for name in _attribute_names(attrs.get("attributes") or {}))
            tag_keys.update(t.split(":", 1)[0] for t in attrs.get("tags") or [] if isinstance(t, str) and ":" in t)

        # Names only, never values; a name can still hold PII (a map keyed by email).
        def clean(items: list[str]) -> list[str]:
            return sorted({redact_log_event(item, self.settings) for item in items})

        fields = clean([name for name, _ in names.most_common(MAX_DESCRIBED_FIELDS)])
        tags = clean(sorted(tag_keys)[:MAX_DESCRIBED_FIELDS])
        partial_note = _partial_note(page)
        if page.events:
            note = (
                f"Sampled from the {len(page.events)} newest matching logs, so rare fields may be missing; pass a "
                "narrower `query` (e.g. service:checkout) to see one service's fields. Use names exactly as "
                "listed: attributes keep their @, tags take none."
            )
        else:
            note = f"No logs matched in the last {window}h; widen `hours` or the query."
        if partial_note:
            note = f"{partial_note} {note}" if page.events else partial_note
        result = LogFieldsResult(
            query=validated,
            window_hours=window,
            sampled_events=len(page.events),
            fields=fields,
            tag_keys=tags,
            correlation_id_candidates=[f for f in fields + tags if CORRELATION_ID_RE.search(f)],
            note=note,
        )
        meta: dict[str, Any] = {
            "field_count": len(fields),
            "truncated": len(names) > MAX_DESCRIBED_FIELDS or len(tag_keys) > MAX_DESCRIBED_FIELDS,
            "partial": partial_note is not None,
        }
        return self.ok(result.to_dict(), meta | self._warnings_meta(page))

    async def list_metrics(self, contains: str | None = None, hours: int = 24) -> dict:
        return await self._cache.acached(
            "dd.list_metrics", self._cache_scope, [contains, hours], self.settings.cache_metadata_ttl_s,
            lambda: self._list_metrics(contains, hours),
        )

    async def _list_metrics(self, contains: str | None, hours: int) -> dict:
        window = self._clamp_hours(hours)
        try:
            metrics = await self._client.list_active_metrics(datetime.now(UTC) - timedelta(hours=window))
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e, METRICS_LIST_PERMISSION)

        needle = (contains or "").strip().lower()
        matched = sorted({m for m in metrics if needle in m.lower()})
        kept = matched[: self.settings.dd_max_rows]
        note = None
        if not matched:
            note = f"No metric reported in the last {window}h matches; widen `hours` or change `contains`."
        elif len(kept) < len(matched):
            note = f"Showing {len(kept)} of {len(matched)} metrics; pass `contains` to narrow the list."
        result = MetricListResult(window_hours=window, metrics=kept, note=note)
        return self.ok(
            result.to_dict(),
            {"metric_count": len(kept), "total_matches": len(matched), "truncated": len(kept) < len(matched)},
        )

    def _series_row(self, series: dict[str, Any]) -> dict[str, Any]:
        points = [(p[0], p[1]) for p in series.get("pointlist") or [] if len(p) == 2 and p[1] is not None]
        values = [v for _, v in points]
        # [unit, per-unit]; either can be null.
        units = [u["name"] for u in series.get("unit") or [] if isinstance(u, dict) and u.get("name")]
        labels = redact_row(
            {
                "metric": series.get("metric"),
                "scope": series.get("scope"),
                "expression": series.get("expression"),
                "unit": "/".join(units) or None,
                "interval_s": series.get("interval"),
            },
            self.settings,
        )
        if self.settings.pii_redaction:
            # Datadog repeats the group's tags in both.
            labels["scope"] = _mask_tag_list(labels["scope"] or "") or None
            labels["expression"] = (
                TAG_GROUP_RE.sub(lambda m: "{" + _mask_tag_list(m[1]) + "}", labels["expression"] or "") or None
            )
        # Values stay out of redaction: a large byte count can look like a card number.
        return labels | {
            "min": min(values, default=None),
            "max": max(values, default=None),
            "avg": sum(values) / len(values) if values else None,
            "points": [[_iso_from_ms(ts), value] for ts, value in points],
        }

    async def run_metrics_query(self, query: str, start: str | None = None, end: str | None = None) -> dict:
        settings = self.settings
        try:
            validated = validate_query(query, METRICS_EMPTY_HINT)
            start_dt, end_dt = self._window(start, end)
            raw = await self._client.query_metrics(validated, start_dt, end_dt)
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e, METRICS_QUERY_PERMISSION)

        series, _, _ = fit_rows_to_budget(
            [self._series_row(s) for s in raw[: settings.dd_max_rows]], settings.dd_max_response_bytes
        )
        truncated = len(series) < len(raw)
        note = None
        if not raw:
            note = "No data. Check the metric name with dd_list_metrics, the tag filter, and the window."
        elif truncated:
            note = f"Returned {len(series)} of {len(raw)} series; group by fewer tags or narrow the window."
        result = MetricsQueryResult(
            executed_query=validated,
            window_start=start_dt.isoformat(),
            window_end=end_dt.isoformat(),
            series=series,
            series_count=len(series),
            note=note,
        )
        return self.ok(result.to_dict(), {"series_count": len(series), "truncated": truncated})

    # --- trace_request --------------------------------------------------------

    @staticmethod
    def trace_query(field: str, value: str) -> str:
        """The search `get_trace_events` runs. Raises ToolError on a bad field or value."""
        return build_field_query(field, value)

    async def get_trace_events(
        self, field: str, value: str, since: datetime, until: datetime, limit: int = 200
    ) -> dict:
        """Logs whose `field` equals `value` in [since, until], oldest first."""
        try:
            query = self.trace_query(field, value)
        except ToolError as e:
            return e.to_response()
        return await self.search_logs(query, since.isoformat(), until.isoformat(), limit, "oldest")
