"""DatadogClient against a mocked API (httpx.MockTransport)."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from opsinsight.core.config import DATADOG_SITES, Settings
from opsinsight.core.errors import ToolError
from opsinsight.integrations.datadog.client import DatadogClient

START = datetime(2026, 12, 1, 10, tzinfo=UTC)
END = datetime(2026, 12, 1, 11, tzinfo=UTC)


def _client(response: httpx.Response, **overrides) -> tuple[DatadogClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    values = {"dd_api_key": "api-k", "dd_app_key": "app-k", "dd_site": "datadoghq.com"} | overrides
    settings = Settings(_env_file=None, **values)
    return DatadogClient(settings, transport=httpx.MockTransport(handler)), requests


async def test_search_logs_request_and_page():
    client, requests = _client(
        httpx.Response(200, json={
            "data": [{"id": "1", "type": "log", "attributes": {"message": "hi"}}],
            "meta": {"status": "timeout", "page": {"after": "cur"}, "warnings": [{"detail": "w"}]},
        }),
        dd_site="us5.datadoghq.com",
        dd_api_key=" api-k\n",
    )

    page = await client.search_logs("status:error", START, END, 5, "-timestamp")

    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.us5.datadoghq.com/api/v2/logs/events/search"
    assert request.headers["DD-API-KEY"] == "api-k"
    assert request.headers["DD-APPLICATION-KEY"] == "app-k"
    assert json.loads(request.content) == {
        "filter": {"query": "status:error", "from": "2026-12-01T10:00:00+00:00", "to": "2026-12-01T11:00:00+00:00"},
        "sort": "-timestamp",
        "page": {"limit": 5},
    }
    assert (len(page.events), page.has_more, page.status, page.warnings) == (1, True, "timeout", [{"detail": "w"}])


async def test_search_spans_uses_the_data_wrapper():
    client, requests = _client(httpx.Response(200, json={"data": [], "meta": {"status": "done"}}))

    page = await client.search_spans("service:a", START, END, 5, "timestamp")

    assert requests[0].url.path == "/api/v2/spans/events/search"
    data = json.loads(requests[0].content)["data"]
    assert data["type"] == "search_request"
    assert data["attributes"]["filter"]["query"] == "service:a"
    assert data["attributes"]["page"] == {"limit": 5}
    assert page.has_more is False


async def test_metrics_endpoints_use_epoch_seconds():
    client, requests = _client(httpx.Response(200, json={"status": "ok", "series": [{"metric": "m"}]}))
    assert await client.query_metrics("avg:m{*}", START, END) == [{"metric": "m"}]
    assert requests[0].method == "GET"
    assert dict(requests[0].url.params) == {
        "query": "avg:m{*}", "from": str(int(START.timestamp())), "to": str(int(END.timestamp()))
    }

    client, requests = _client(httpx.Response(200, json={"metrics": ["a", "b"], "from": "1"}))
    assert await client.list_active_metrics(START) == ["a", "b"]
    assert dict(requests[0].url.params) == {"from": str(int(START.timestamp()))}


async def test_metrics_error_in_a_200_body_is_raised():
    client, _ = _client(httpx.Response(200, json={"status": "error", "error": "Error parsing query", "series": []}))
    with pytest.raises(ToolError) as exc:
        await client.query_metrics("nope", START, END)
    assert exc.value.rule == "metrics_query_error"
    assert "Error parsing query" in exc.value.detail


@pytest.mark.parametrize("overrides", [{"dd_api_key": None}, {"dd_app_key": None}, {"dd_app_key": " "}])
async def test_missing_keys_fail_before_any_request(overrides):
    client, requests = _client(httpx.Response(200, json={}), **overrides)
    with pytest.raises(ToolError) as exc:
        await client.search_logs("*", START, END, 1, "timestamp")
    assert exc.value.rule == "missing_credentials"
    assert requests == []


@pytest.mark.parametrize("response", [httpx.Response(200, text="<html>"), httpx.Response(200, json=[1])])
async def test_unexpected_bodies_are_structured_errors(response):
    client, _ = _client(response)
    with pytest.raises(ToolError) as exc:
        await client.search_logs("*", START, END, 1, "timestamp")
    assert exc.value.rule == "datadog_api_error"


@pytest.mark.parametrize("name", ["DD_API_KEY", "DD_APP_KEY"])
@pytest.mark.parametrize("key", ["\u201csecret\u201d", "secret\nx"])
async def test_malformed_keys_are_named_but_not_echoed(name, key):
    client, requests = _client(httpx.Response(200, json={}), **{name.lower(): key})
    with pytest.raises(ToolError) as exc:
        await client.search_logs("*", START, END, 1, "timestamp")
    assert exc.value.rule == "invalid_credentials"
    assert name in exc.value.message
    assert "secret" not in str(exc.value.to_response())
    assert requests == []


@pytest.mark.parametrize("site", ["https://datadoghq.com", "app.datadoghq.com", "datadoghq.com.evil.example"])
async def test_unknown_site_is_rejected_before_the_keys_are_sent(site):
    client, requests = _client(httpx.Response(200, json={}), dd_site=site)
    with pytest.raises(ToolError) as exc:
        await client.search_logs("*", START, END, 1, "timestamp")
    assert exc.value.rule == "invalid_site"
    assert exc.value.allowed == list(DATADOG_SITES)
    assert requests == []


async def test_metrics_error_is_redacted_before_it_is_cut():
    error = "x" * 480 + " john.doe@example.com"  # the 500-char cut lands inside the address
    client, _ = _client(httpx.Response(200, json={"status": "error", "error": error}))
    with pytest.raises(ToolError) as exc:
        await client.query_metrics("q", START, END)
    assert "john" not in exc.value.detail
