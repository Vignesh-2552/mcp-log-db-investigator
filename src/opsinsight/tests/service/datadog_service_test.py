import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from opsinsight.core.config import Settings
from opsinsight.core.errors import ToolError
from opsinsight.core.redaction import luhn_valid
from opsinsight.core.response_cache import MemoryBackend, ResponseCache
from opsinsight.integrations.datadog.models import EventPage
from opsinsight.service.datadog_service import DatadogService

START, END = "2026-12-01T10:00:00Z", "2026-12-01T11:00:00Z"


class _FakeDatadog:
    def __init__(self, page=None, series=None, metrics=None, exc=None):
        self.page = page or EventPage([], status="done")
        self.series = series or []
        self.metrics = metrics or []
        self.exc = exc
        self.calls: list[tuple] = []

    def _answer(self, value, *call):
        self.calls.append(call)
        if self.exc:
            raise self.exc
        return value

    async def search_logs(self, *args):
        return self._answer(self.page, "logs", *args)

    async def search_spans(self, *args):
        return self._answer(self.page, "spans", *args)

    async def query_metrics(self, *args):
        return self._answer(self.series, "query", *args)

    async def list_active_metrics(self, *args):
        return self._answer(self.metrics, "list", *args)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **({"dd_api_key": "api-secret", "dd_app_key": "app-secret"} | overrides))


def _service(fake: _FakeDatadog, cache=None, **overrides) -> DatadogService:
    kwargs = {"cache": cache} if cache else {}
    return DatadogService(_settings(**overrides), client_factory=lambda s: fake, **kwargs)


def _log(message="boom", **attributes) -> dict:
    return {"id": "x", "type": "log", "attributes": {
        "timestamp": "2026-12-01T10:30:00.000Z", "service": "checkout", "status": "error", "host": "h1",
        "message": message, "tags": ["env:prod", "team:pay"], "attributes": attributes,
    }}


# --- search -------------------------------------------------------------------


async def test_search_logs_returns_redacted_rows():
    fake = _FakeDatadog(EventPage([_log("mail a@b.com", usr={"phone": "12345", "id": "u1"})], status="done"))

    result = await _service(fake).search_logs(" status:error ", START, END, limit=5)

    assert result["ok"] is True
    [row] = result["data"]["rows"]
    assert row["message"] == "mail [REDACTED_EMAIL]"
    # Masked by key, not by pattern: only works while attributes stay nested.
    assert row["attributes"]["usr"] == {"phone": "[REDACTED]", "id": "u1"}
    assert result["data"]["executed_query"] == "status:error"
    assert result["meta"] == {"row_count": 1, "truncated": False, "partial": False}
    assert result["data"]["note"] is None
    assert fake.calls == [("logs", "status:error", datetime(2026, 12, 1, 10, tzinfo=UTC),
                           datetime(2026, 12, 1, 11, tzinfo=UTC), 5, "-timestamp")]


CARD_LIKE_ID = next(
    str(n) for n in range(4_000_000_000_000_000_000, 4_000_000_000_000_000_100) if luhn_valid(str(n))
)


async def test_tags_and_flat_dotted_keys_are_masked_by_key():
    log = _log(**{"usr.phone": "12345", "usr.name": "x", "list": [{"db.password": "p"}]})
    log["attributes"]["tags"] = ["ssn:123-45-6789", "usr.phone:12345", "env:prod", "plain"]
    span = {"attributes": {"tags": ["phone:12345"], "custom": {"usr.phone": "12345"}}}

    [row] = (await _service(_FakeDatadog(EventPage([log]))).search_logs("*"))["data"]["rows"]
    assert row["tags"] == ["ssn:[REDACTED]", "usr.phone:[REDACTED]", "env:prod", "plain"]
    assert row["attributes"] == {"usr.phone": "[REDACTED]", "usr.name": "x", "list": [{"db.password": "[REDACTED]"}]}

    [row] = (await _service(_FakeDatadog(EventPage([span]))).search_spans("*"))["data"]["rows"]
    assert row["tags"] == ["phone:[REDACTED]"]
    assert row["custom"] == {"usr.phone": "[REDACTED]"}

    [row] = (await _service(_FakeDatadog(EventPage([log])), pii_redaction=False).search_logs("*"))["data"]["rows"]
    assert row["tags"][0] == "ssn:123-45-6789"
    assert row["attributes"]["usr.phone"] == "12345"


async def test_header_keys_and_pii_used_as_a_key_are_masked():
    attributes = {"http": {"headers": {"x-api-key": "live_abc"}}, "by": {"a@b.com": 1, "c@d.com": {"n": 2}}}

    [row] = (await _service(_FakeDatadog(EventPage([_log(**attributes)]))).search_logs("*"))["data"]["rows"]

    assert row["attributes"] == {
        "http": {"headers": {"x-api-key": "[REDACTED]"}},
        "by": {"[REDACTED_EMAIL]": 1, "[REDACTED_EMAIL]_2": {"n": 2}},
    }


async def test_warnings_mark_results_partial_and_uncached():
    fake = _FakeDatadog(EventPage([], status="done", warnings=[{"detail": "unknown index"}]))
    service = _service(fake, cache=ResponseCache(MemoryBackend()))

    result = await service.search_logs("*")
    assert result["meta"]["partial"] is True
    assert "may be incomplete" in result["data"]["note"]
    assert "No events matched" not in result["data"]["note"]

    for _ in range(2):
        assert (await service.describe_log_fields())["meta"]["partial"] is True
    assert len(fake.calls) == 3


async def test_log_rows_keep_card_like_trace_ids():
    log = _log(**{"dd": {"trace_id": CARD_LIKE_ID, "span_id": int(CARD_LIKE_ID)}, "dd.trace_id": CARD_LIKE_ID,
                  "card": CARD_LIKE_ID})

    [row] = (await _service(_FakeDatadog(EventPage([log]))).search_logs("*"))["data"]["rows"]

    assert row["attributes"] == {
        "dd": {"trace_id": CARD_LIKE_ID, "span_id": int(CARD_LIKE_ID)},
        "dd.trace_id": CARD_LIKE_ID,
        "card": "[REDACTED_CARD]",
    }


async def test_one_huge_event_does_not_hide_the_others():
    page = EventPage([_log("x" * 1_200_000, stack="y" * 50_000), _log("small")])

    result = await _service(_FakeDatadog(page)).search_logs("*")

    big, small = result["data"]["rows"]
    assert "[truncated 1200000b]" in big["message"]
    assert "[truncated 50000b]" in big["attributes"]["stack"]
    assert small["message"] == "small"
    assert result["meta"]["truncated"] is False


async def test_note_says_when_the_first_event_alone_is_over_the_cap():
    page = EventPage([_log(**{f"k{i}": "v" * 20 for i in range(100)})])
    result = await _service(_FakeDatadog(page), dd_max_response_bytes=500).search_logs("*")
    assert result["data"]["rows"] == []
    assert result["meta"]["truncated"] is True
    assert "first event alone" in result["data"]["note"]


async def test_search_reports_partial_and_truncated_results():
    page = EventPage([_log()], has_more=True, status="timeout", warnings=[{"title": "t", "detail": "index a@b.com"}])

    result = await _service(_FakeDatadog(page)).search_logs("*", START, END)

    assert result["meta"]["partial"] is True
    assert result["meta"]["truncated"] is True
    assert result["meta"]["warnings"] == ["index [REDACTED_EMAIL]"]
    assert "partial results" in result["data"]["note"]
    assert "More events match" in result["data"]["note"]


async def test_search_caps_rows_to_the_response_budget_and_limit():
    fake = _FakeDatadog(EventPage([_log("x" * 200) for _ in range(20)], status="done"))

    result = await _service(fake, dd_max_response_bytes=1500, dd_max_rows=50).search_logs("*", START, END, limit=900)

    assert fake.calls[0][4] == 50
    assert 0 < result["meta"]["row_count"] < 20
    assert result["meta"]["truncated"] is True
    assert "capped at 1500 bytes" in result["data"]["note"]


async def test_empty_search_points_to_field_discovery():
    result = await _service(_FakeDatadog()).search_logs("@nope:1", START, END)
    assert result["ok"] is True
    assert "dd_describe_log_fields" in result["data"]["note"]


async def test_spans_keep_card_like_ids_and_compute_duration():
    span_id = next(str(n) for n in range(4_000_000_000_000_000, 4_000_000_000_000_100) if luhn_valid(str(n)))
    span = {"id": "s", "type": "spans", "attributes": {
        "trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": span_id, "parent_id": "not an id a@b.com",
        "service": "checkout", "resource_name": "GET /pay",
        "start_timestamp": "2026-12-01T10:30:00.000Z", "end_timestamp": "2026-12-01T10:30:01.250Z",
        "custom": {"card": span_id}, "retained_by": "x",
    }}
    fake = _FakeDatadog(EventPage([span], status="done"))

    result = await _service(fake).search_spans("service:checkout", START, END, order="oldest")

    [row] = result["data"]["rows"]
    assert row["span_id"] == span_id
    assert row["trace_id"] == "0af7651916cd43dd8448eb211c80319c"
    assert row["parent_id"] == "not an id [REDACTED_EMAIL]"
    assert row["custom"] == {"card": "[REDACTED_CARD]"}
    assert row["duration_ms"] == 1250
    assert "retained_by" not in row
    assert fake.calls[0][0] == "spans"
    assert fake.calls[0][5] == "timestamp"


@pytest.mark.parametrize(
    ("args", "rule"),
    [
        (("", START, END), "empty_query"),
        (("*", "2026-12-01T00:00:00Z", "2026-12-20T00:00:00Z"), "window_too_large"),
        (("*", END, START), "invalid_window"),
        (("*", "yesterday", None), "invalid_timestamp"),
    ],
)
async def test_guardrails_reject_before_calling_datadog(args, rule):
    fake = _FakeDatadog()
    for method in ("search_logs", "search_spans", "run_metrics_query"):
        result = await getattr(_service(fake), method)(*args)
        assert result["error"]["rule"] == rule
    assert fake.calls == []


# --- errors -------------------------------------------------------------------


def _http_error(status: int, text: str = "", headers=None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.datadoghq.com/x")
    return httpx.HTTPStatusError("e", request=request, response=httpx.Response(status, text=text, headers=headers))


@pytest.mark.parametrize(
    ("method", "args", "permission"),
    [
        ("search_logs", ("*",), "logs_read_data"),
        ("describe_log_fields", (), "logs_read_data"),
        ("search_spans", ("*",), "apm_read"),
        ("run_metrics_query", ("avg:m{*}",), "timeseries_query"),
        ("list_metrics", (), "metrics_read"),
    ],
)
async def test_auth_errors_name_the_missing_permission(method, args, permission):
    result = await getattr(_service(_FakeDatadog(exc=_http_error(403, "Forbidden a@b.com"))), method)(*args)
    assert result["error"]["rule"] == "auth_failed"
    assert permission in result["error"]["detail"]
    assert "a@b.com" not in result["error"]["detail"]


async def test_rate_limit_and_other_http_errors():
    limited = _FakeDatadog(exc=_http_error(429, headers={"X-RateLimit-Reset": "17"}))
    result = await _service(limited).search_logs("*")
    assert result["error"]["rule"] == "rate_limited"
    assert "17s" in result["error"]["detail"]

    result = await _service(_FakeDatadog(exc=_http_error(400, "bad query"))).search_logs("*")
    assert result["error"]["rule"] == "datadog_http_error"
    assert result["error"]["detail"] == "bad query"

    cut_inside_email = "x" * 480 + " john.doe@example.com"
    result = await _service(_FakeDatadog(exc=_http_error(400, cut_inside_email))).search_logs("*")
    assert "john" not in result["error"]["detail"]


async def test_connection_errors_never_echo_the_exception_text():
    # httpx includes the raw header value (the key) in "illegal header" errors.
    exc = httpx.LocalProtocolError("Illegal header value b'app-secret'")
    result = await _service(_FakeDatadog(exc=exc)).search_logs("*")
    assert result["error"]["rule"] == "datadog_connection_error"
    assert "app-secret" not in json.dumps(result)
    assert "LocalProtocolError" in result["error"]["detail"]


async def test_tool_errors_from_the_client_become_responses():
    fake = _FakeDatadog(exc=ToolError(rule="missing_credentials", message="m"))
    service = _service(fake)
    for call in (service.search_logs("*"), service.describe_log_fields(), service.list_metrics(),
                 service.run_metrics_query("avg:m{*}")):
        assert (await call)["error"]["rule"] == "missing_credentials"


# --- describe_log_fields --------------------------------------------------------


async def test_describe_log_fields_returns_query_ready_names_without_values():
    page = EventPage([
        _log(requestId="r-1", http={"status_code": 500, "url": {"path": "/pay"}}, items=[{"a": 1}]),
        _log(by_user={"a@b.com": 3}),
    ], status="done")

    result = await _service(_FakeDatadog(page)).describe_log_fields("service:checkout", hours=2)

    data = result["data"]
    assert data["fields"] == sorted([
        "@[REDACTED_EMAIL]", "@http.status_code", "@http.url.path", "@items", "@requestId",
        "host", "message", "service", "status",
    ])
    assert data["tag_keys"] == ["env", "team"]
    assert data["correlation_id_candidates"] == ["@requestId"]
    assert data["sampled_events"] == 2
    assert "r-1" not in json.dumps(result)
    assert result["meta"]["truncated"] is False


async def test_describe_log_fields_notes_an_empty_sample():
    result = await _service(_FakeDatadog()).describe_log_fields()
    assert result["data"]["fields"] == []
    assert "No logs matched" in result["data"]["note"]


async def test_timed_out_field_sample_is_flagged_and_not_cached():
    fake = _FakeDatadog(EventPage([], status="timeout", warnings=[{"detail": "slow index"}]))
    service = _service(fake, cache=ResponseCache(MemoryBackend()))

    for _ in range(2):
        result = await service.describe_log_fields()
        assert result["meta"]["partial"] is True
        assert result["meta"]["warnings"] == ["slow index"]
        assert "timed out" in result["data"]["note"]
        assert "No logs matched" not in result["data"]["note"]
    assert len(fake.calls) == 2

    fake.page = EventPage([_log(requestId="r")], status="timeout")
    result = await service.describe_log_fields()
    assert "timed out" in result["data"]["note"]
    assert "Sampled from" in result["data"]["note"]


# --- metrics --------------------------------------------------------------------


async def test_list_metrics_filters_sorts_and_caps():
    fake = _FakeDatadog(metrics=["pg.b", "sys.cpu", "PG.a", "pg.c"])

    result = await _service(fake, dd_max_rows=2).list_metrics("pg", hours=6)

    assert result["data"]["metrics"] == ["PG.a", "pg.b"]
    assert result["meta"] == {"metric_count": 2, "total_matches": 3, "truncated": True}
    since = fake.calls[0][1]
    assert timedelta(hours=5.9) < datetime.now(UTC) - since < timedelta(hours=6.1)

    empty = await _service(fake).list_metrics("zzz")
    assert "No metric" in empty["data"]["note"]


async def test_run_metrics_query_shapes_series():
    series = [{
        "metric": "disk.used", "scope": "host:h1,owner:a@b.com,phone:12345", "expression": "avg:disk.used{host:h1,phone:12345}", "interval": 60,
        "unit": [{"name": "byte"}, {"name": "second"}],
        # A 16-digit byte count that passes the card checksum must stay a number.
        "pointlist": [[1764583200000, 4111111111111111], [1764583260000, None], [1764583320000, 1.0]],
    }]

    result = await _service(_FakeDatadog(series=series)).run_metrics_query("avg:disk.used{*}", START, END)

    [row] = result["data"]["series"]
    assert row["scope"] == "host:h1,owner:[REDACTED_EMAIL],phone:[REDACTED]"
    assert row["expression"] == "avg:disk.used{host:h1,phone:[REDACTED]}"
    assert row["unit"] == "byte/second"
    assert row["max"] == 4111111111111111
    assert row["min"] == 1.0
    assert row["points"][0] == ["2025-12-01T10:00:00+00:00", 4111111111111111]
    assert len(row["points"]) == 2
    assert result["meta"] == {"series_count": 1, "truncated": False}


async def test_run_metrics_query_handles_no_data_and_too_many_series():
    result = await _service(_FakeDatadog()).run_metrics_query("avg:nope{*}")
    assert "dd_list_metrics" in result["data"]["note"]

    fake = _FakeDatadog(series=[{"metric": "m", "scope": f"host:{i}", "unit": None, "pointlist": []} for i in range(5)])
    result = await _service(fake, dd_max_rows=2).run_metrics_query("avg:m{*} by {host}")
    assert result["meta"] == {"series_count": 2, "truncated": True}
    assert result["data"]["series"][0]["avg"] is None


# --- cache ----------------------------------------------------------------------


async def test_inventories_are_cached_but_searches_are_not():
    fake = _FakeDatadog(EventPage([_log()], status="done"), metrics=["m"])
    service = _service(fake, cache=ResponseCache(MemoryBackend()))

    for _ in range(2):
        await service.describe_log_fields()
        await service.list_metrics()
        await service.search_logs("*")
        await service.run_metrics_query("avg:m{*}")

    assert [c[0] for c in fake.calls] == ["logs", "list", "logs", "query", "logs", "query"]


def test_cache_scope_changes_with_whatever_changes_the_response():
    def scope(**overrides):
        return _service(_FakeDatadog(), **overrides)._cache_scope

    scopes = {scope(), scope(dd_site="datadoghq.eu"), scope(dd_app_key="other"), scope(pii_redaction=False),
              scope(dd_max_rows=7)}
    assert len(scopes) == 5
    assert "app-secret" not in "".join(scopes)
