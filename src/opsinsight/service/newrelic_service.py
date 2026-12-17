from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from opsinsight.core.config import Settings
from opsinsight.core.errors import ToolError
from opsinsight.core.field_heuristics import CORRELATION_ID_RE as _CORRELATION_ID_RE
from opsinsight.core.limits import fit_rows_to_budget
from opsinsight.core.redaction import enabled as redaction_enabled
from opsinsight.core.redaction import redact_row, redact_text
from opsinsight.core.response_cache import NULL_CACHE, ResponseCache, scope_fingerprint
from opsinsight.integrations.newrelic.client import run_nrql
from opsinsight.integrations.newrelic.constants import EVENT_TYPE_RE
from opsinsight.integrations.newrelic.guardrail import (
    build_nrql_string_literal,
    enforce_nrql_window,
    validate_attribute_name,
    validate_event_type,
    validate_nrql,
)
from opsinsight.integrations.newrelic.models import (
    EventTypesResult,
    LogFieldsResult,
    NrqlQueryResult,
)
from opsinsight.integrations.newrelic.queries import (
    build_keyset_query,
    build_show_event_types_query,
    build_trace_query,
)
from opsinsight.service.base import BaseService


def _redact_scalar(value: Any, settings: Any) -> Any:
    """A non-mapping NRQL row is stringified and masked instead of skipped."""
    if not redaction_enabled(settings):
        return value
    return redact_text(value if isinstance(value, str) else str(value))


class NewRelicService(BaseService):
    """Business logic for every New Relic-backed tool. The NRQL runner is
    constructor-injected (defaulting to the real NerdGraph client) so tests
    can substitute a fake via the constructor instead of monkeypatching
    module globals — dependency inversion instead of patching."""

    def __init__(
        self,
        settings: Settings,
        run_nrql_fn: Callable[[str, Settings], Awaitable[dict]] = run_nrql,
        cache: ResponseCache = NULL_CACHE,
    ) -> None:
        super().__init__(settings)
        self._run_nrql = run_nrql_fn
        # Event-type and attribute inventories only; NRQL results use
        # relative windows (`SINCE 1 hour ago`) and are never cached.
        self._cache = cache
        self._cache_scope = scope_fingerprint(
            "nr", settings.new_relic_account_id, settings.new_relic_region, settings.pii_redaction
        )

    @staticmethod
    def _httpx_error_response(e: httpx.HTTPError) -> dict:
        if isinstance(e, httpx.HTTPStatusError):
            return ToolError(
                rule="newrelic_http_error",
                message=f"New Relic API returned HTTP {e.response.status_code}.",
                detail=redact_text(e.response.text[:500]),
            ).to_response()
        return ToolError(
            rule="newrelic_connection_error", message="Could not reach New Relic API.", detail=redact_text(str(e))
        ).to_response()

    async def describe_log_fields(self, event_type: str = "Log", hours: int = 1) -> dict:
        return await self._cache.acached(
            "nr.describe_log_fields", self._cache_scope, [event_type, hours], self.settings.cache_metadata_ttl_s,
            lambda: self._describe_log_fields(event_type, hours),
        )

    async def _describe_log_fields(self, event_type: str, hours: int) -> dict:
        settings = self.settings
        if not EVENT_TYPE_RE.match(event_type):
            return ToolError(
                rule="invalid_event_type",
                message="event_type must be a bare identifier (letters, digits, underscore).",
                detail=f"Got: {event_type!r}",
            ).to_response()

        window = max(1, min(hours, settings.nr_max_window_hours))
        query = build_keyset_query(event_type, window)
        try:
            validated_query = validate_nrql(query, settings.nr_max_rows)
            result = await self._run_nrql(validated_query, settings)
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e)

        rows = result["results"]
        keys = sorted(rows[0].get("keyset", [])) if rows and isinstance(rows[0], dict) else []
        correlation_candidates = sorted(k for k in keys if _CORRELATION_ID_RE.search(k))
        note = None
        if not keys:
            note = (
                f"No {event_type} events found in the last {window}h — widen `hours` or "
                "confirm the event type name (e.g. Log, Transaction, Span)."
            )

        result_model = LogFieldsResult(
            event_type=event_type,
            window_hours=window,
            fields=keys,
            correlation_id_candidates=correlation_candidates,
            note=note,
        )
        return self.ok(result_model.to_dict(), {"field_count": len(keys)})

    async def list_event_types(self, hours: int = 24) -> dict:
        return await self._cache.acached(
            "nr.list_event_types", self._cache_scope, [hours], self.settings.cache_metadata_ttl_s,
            lambda: self._list_event_types(hours),
        )

    async def _list_event_types(self, hours: int) -> dict:
        settings = self.settings
        window = max(1, min(hours, settings.nr_max_window_hours))
        query = build_show_event_types_query(window)
        try:
            result = await self._run_nrql(query, settings)
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e)

        rows = result["results"]
        event_types = sorted(
            {v for row in rows if isinstance(row, dict) for v in row.values() if isinstance(v, str)}
        )
        note = None
        if not event_types:
            note = f"No event types found with data in the last {window}h — widen `hours`."

        result_model = EventTypesResult(window_hours=window, event_types=event_types, note=note)
        return self.ok(result_model.to_dict(), {"event_type_count": len(event_types)})

    async def run_nrql_query(self, query: str, limit: int = 100) -> dict:
        settings = self.settings
        try:
            validated_query = enforce_nrql_window(
                validate_nrql(query, settings.nr_max_rows, requested_limit=limit),
                settings.nr_default_window_hours,
                settings.nr_max_window_hours,
            )
            result = await self._run_nrql(validated_query, settings)
        except ToolError as e:
            return e.to_response()
        except httpx.HTTPError as e:
            return self._httpx_error_response(e)

        rows = result["results"]
        rows = [
            redact_row(r, settings) if isinstance(r, dict) else _redact_scalar(r, settings) for r in rows
        ]
        fetched = len(rows)
        rows, truncated, _ = fit_rows_to_budget(rows, settings.nr_max_response_bytes)
        meta: dict = {"row_count": len(rows), "truncated": truncated}
        if truncated:
            meta["truncation_note"] = (
                f"Response capped at {settings.nr_max_response_bytes} bytes: returned {len(rows)} of "
                f"{fetched} rows. SELECT fewer attributes, aggregate (count/FACET), or narrow WHERE."
            )

        result_model = NrqlQueryResult(
            executed_query=validated_query,
            rows=rows,
            row_count=len(rows),
            metadata=result["metadata"],
        )
        return self.ok(result_model.to_dict(), meta)

    @staticmethod
    def trace_query(event_type: str, field: str, value: str, since: datetime, until: datetime) -> str:
        """The NRQL `get_trace_events` runs (before LIMIT is added). Raises
        ToolError on a bad event type, field or value."""
        validate_event_type(event_type)
        validate_attribute_name(field)
        literal = build_nrql_string_literal(value)
        return build_trace_query(
            event_type, field, literal, int(since.timestamp() * 1000), int(until.timestamp() * 1000)
        )

    async def get_trace_events(
        self,
        event_type: str,
        field: str,
        value: str,
        since: datetime,
        until: datetime,
        limit: int = 200,
    ) -> dict:
        """Every `event_type` event whose `field` equals `value` in [since, until].
        Builds the NRQL from validated parts, then runs it through the same
        guardrail/window/redaction path as `run_nrql_query`."""
        try:
            query = self.trace_query(event_type, field, value, since, until)
        except ToolError as e:
            return e.to_response()
        response = await self.run_nrql_query(query, limit)
        if response.get("ok"):
            response["data"].update({"event_type": event_type, "field": field, "value": value})
        return response
