"""Datadog HTTP API I/O (read-only endpoints only). No validation here: queries
and windows arrive already checked; HTTP errors propagate as `httpx.HTTPError`
for the service to translate."""

from datetime import datetime
from typing import Any

import httpx

from opsinsight.core.config import DATADOG_SITES, Settings
from opsinsight.core.errors import ToolError
from opsinsight.core.logging_config import get_logger
from opsinsight.core.redaction import redact_text
from opsinsight.integrations.datadog.constants import (
    HTTP_TIMEOUT_S,
    LOGS_SEARCH_PATH,
    METRICS_LIST_PATH,
    METRICS_QUERY_PATH,
    SPANS_SEARCH_PATH,
)
from opsinsight.integrations.datadog.models import EventPage

logger = get_logger("datadog.client")


def _event_page(payload: dict[str, Any]) -> EventPage:
    meta = payload.get("meta") or {}
    return EventPage(
        events=[e for e in payload.get("data") or [] if isinstance(e, dict)],
        has_more=bool((meta.get("page") or {}).get("after")),
        status=meta.get("status"),
        warnings=meta.get("warnings") or [],
    )


class DatadogClient:
    """Implements `service.ports.DatadogApi`."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        settings = self._settings
        if not settings.dd_configured:
            raise ToolError(
                rule="missing_credentials",
                message="DD_API_KEY and DD_APP_KEY must be set (in .env or the MCP client config's env block).",
            )
        if settings.dd_site not in DATADOG_SITES:
            # Checked here, not in Settings: DD_SITE is also the Datadog Agent's
            # variable, and a bad value must not stop the other sources.
            raise ToolError(
                rule="invalid_site",
                message="DD_SITE is not a known Datadog site.",
                detail=f"Got {settings.dd_site!r}. Use the bare site, without https:// or an app./api. prefix.",
                allowed=list(DATADOG_SITES),
            )
        api_key = settings.dd_api_key.get_secret_value().strip()
        app_key = settings.dd_app_key.get_secret_value().strip()
        for name, key in (("DD_API_KEY", api_key), ("DD_APP_KEY", app_key)):
            if not (key.isascii() and key.isprintable()):
                # httpx would raise UnicodeEncodeError, which nothing upstream handles.
                raise ToolError(
                    rule="invalid_credentials",
                    message=f"{name} contains characters that can't be part of a Datadog key.",
                    detail="Paste it again without curly quotes, line breaks or other special characters.",
                )
        logger.info("Datadog %s %s on %s", method, path, settings.dd_site)
        async with httpx.AsyncClient(
            base_url=settings.dd_api_url, timeout=HTTP_TIMEOUT_S, transport=self._transport
        ) as client:
            response = await client.request(
                method,
                path,
                headers={
                    "DD-API-KEY": api_key,
                    "DD-APPLICATION-KEY": app_key,
                    "Accept": "application/json",
                },
                **kwargs,
            )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as e:
            raise ToolError(rule="datadog_api_error", message="Datadog API returned a non-JSON response.") from e
        if not isinstance(payload, dict):
            raise ToolError(rule="datadog_api_error", message="Datadog API returned an unexpected response.")
        return payload

    async def search_logs(self, query: str, start: datetime, end: datetime, limit: int, sort: str) -> EventPage:
        payload = await self._request(
            "POST",
            LOGS_SEARCH_PATH,
            json={
                "filter": {"query": query, "from": start.isoformat(), "to": end.isoformat()},
                "sort": sort,
                "page": {"limit": limit},
            },
        )
        return _event_page(payload)

    async def search_spans(self, query: str, start: datetime, end: datetime, limit: int, sort: str) -> EventPage:
        payload = await self._request(
            "POST",
            SPANS_SEARCH_PATH,
            json={
                "data": {
                    "type": "search_request",
                    "attributes": {
                        "filter": {"query": query, "from": start.isoformat(), "to": end.isoformat()},
                        "sort": sort,
                        "page": {"limit": limit},
                    },
                }
            },
        )
        return _event_page(payload)

    async def query_metrics(self, query: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET",
            METRICS_QUERY_PATH,
            # This endpoint takes epoch seconds, unlike the search endpoints.
            params={"query": query, "from": int(start.timestamp()), "to": int(end.timestamp())},
        )
        # A bad metrics query comes back as HTTP 200 with an error in the body.
        if payload.get("error") or payload.get("status") not in (None, "ok"):
            raise ToolError(
                rule="metrics_query_error",
                message="Datadog rejected the metrics query.",
                detail=redact_text(str(payload.get("error") or payload.get("message") or payload.get("status")))[:500],
            )
        return payload.get("series") or []

    async def list_active_metrics(self, since: datetime) -> list[str]:
        payload = await self._request("GET", METRICS_LIST_PATH, params={"from": int(since.timestamp())})
        return [m for m in payload.get("metrics") or [] if isinstance(m, str)]
