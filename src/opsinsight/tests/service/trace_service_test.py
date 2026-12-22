import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from opsinsight.core.config import get_settings
from opsinsight.core.errors import NewRelicGuardrailError
from opsinsight.integrations.datadog.models import EventPage
from opsinsight.integrations.newrelic.guardrail import (
    build_nrql_string_literal,
    validate_attribute_name,
    validate_nrql,
)
from opsinsight.service.cloudwatch_logs_service import CloudWatchLogsService
from opsinsight.service.datadog_service import DatadogService
from opsinsight.service.newrelic_service import NewRelicService
from opsinsight.service.trace_models import SourceResult, SourceStatus, TraceJob
from opsinsight.service.trace_service import TraceService
from opsinsight.service.trace_sources import default_trace_sources, timeline_event

LOG_GROUP = "/aws/ecs/test-svc"
NOW = datetime.now(UTC).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _cw_time(dt: datetime) -> str:
    # Logs Insights' @timestamp format.
    return dt.strftime("%Y-%m-%d %H:%M:%S.000")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLOUDWATCH_ALLOWED_LOG_GROUP", f"{LOG_GROUP},/aws/ecs/other")
    monkeypatch.setenv("NEW_RELIC_API_KEY", "test-key")
    monkeypatch.setenv("NEW_RELIC_ACCOUNT_ID", "123")
    monkeypatch.setenv("DD_API_KEY", "")  # tests opt in; beats any value in a local .env
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _FakeInsightsClient:
    def __init__(self, rows: list[dict], bytes_scanned: int = 100, status: str = "Complete"):
        self.results = [[{"field": k, "value": v} for k, v in row.items()] for row in rows]
        self.bytes_scanned = bytes_scanned
        self.status = status
        self.started: dict | None = None
        self.stopped: list[str] = []

    def start_query(self, **kwargs):
        self.started = kwargs
        return {"queryId": "q-1"}

    def get_query_results(self, queryId):
        return {
            "status": self.status,
            "results": self.results,
            "statistics": {"bytesScanned": self.bytes_scanned},
        }

    def stop_query(self, queryId):
        self.stopped.append(queryId)


class _FakeDbService:
    def __init__(self, response: dict | None = None, delay: float = 0, exc: Exception | None = None):
        self.response = response
        self.delay = delay
        self.exc = exc
        self.calls: list[tuple[str, str]] = []
        self.limits: list[int | None] = []

    async def search_by_identifier(self, identifier: str, id_type: str, limit: int | None = None) -> dict:
        self.calls.append((identifier, id_type))
        self.limits.append(limit)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.response


def _db_ok(matches: list[dict], note: str | None = None) -> dict:
    return {
        "ok": True,
        "data": {"matches": matches, "data_freshness_note": note},
        "meta": {"row_count": sum(len(m["rows"]) for m in matches), "truncated": False},
    }


def _build(
    cw_rows: list[dict] | None = None,
    nr_rows: list[dict] | None = None,
    db: _FakeDbService | None = None,
    nr_fn=None,
    cw_client=None,
    dd_client=None,
) -> tuple[TraceService, _FakeInsightsClient, list[str]]:
    settings = get_settings()
    cw_client = cw_client or _FakeInsightsClient(cw_rows or [])
    nr_queries: list[str] = []

    async def fake_run_nrql(query, _settings):
        nr_queries.append(query)
        return {"results": nr_rows or [], "metadata": {}}

    sources = default_trace_sources(
        settings,
        database_service=db or _FakeDbService(_db_ok([])),
        cloudwatch_logs_service=CloudWatchLogsService(settings, logs_client_factory=lambda s: cw_client),
        newrelic_service=NewRelicService(settings, run_nrql_fn=nr_fn or fake_run_nrql),
        datadog_service=DatadogService(settings, client_factory=lambda s: dd_client),
    )
    service = TraceService(settings, sources)
    return service, cw_client, nr_queries


def _window() -> tuple[str, str]:
    return _iso(NOW - timedelta(hours=1)), _iso(NOW)


async def test_merges_all_three_sources_into_one_sorted_timeline():
    t = NOW - timedelta(minutes=30)
    db = _FakeDbService(
        _db_ok([{"table": "public.orders", "column": "order_id",
                 "rows": [{"order_id": "R-1", "created_at": t}]}])
    )
    service, _, nr_queries = _build(
        cw_rows=[{"@timestamp": _cw_time(t + timedelta(seconds=20)), "@message": "payment failed"}],
        nr_rows=[{"timestamp": int((t + timedelta(seconds=10)).timestamp() * 1000), "message": "POST /pay"}],
        db=db,
    )
    start, end = _window()

    result = await service.trace_request("R-1", start, end, db_id_type="order_id")

    assert result["ok"] is True
    timeline = result["data"]["timeline"]
    assert [e["source"] for e in timeline] == ["db", "newrelic", "cloudwatch"]
    assert [e["summary"] for e in timeline][1:] == ["POST /pay", "payment failed"]
    assert timeline[0]["origin"] == "public.orders"
    assert timeline[1]["timestamp"] == _iso(t + timedelta(seconds=10))
    assert all(e["in_window"] for e in timeline)
    assert result["meta"]["event_count"] == 3
    assert result["meta"]["bytes_scanned"] == 100
    sources = result["data"]["sources"]
    assert {k: v["status"] for k, v in sources.items()} == {"cloudwatch": "ok", "newrelic": "ok", "datadog": "skipped", "db": "ok"}
    assert 'filter requestId = "R-1"' in sources["cloudwatch"]["executed_query"]
    assert "WHERE `requestId` = 'R-1'" in nr_queries[0]
    assert db.calls == [("R-1", "order_id")]


async def test_cloudwatch_searches_all_log_groups_in_one_query():
    service, cw_client, _ = _build()
    start, end = _window()

    await service.trace_request("R-1", start, end, sources=["cloudwatch"])

    assert sorted(cw_client.started["logGroupNames"]) == ["/aws/ecs/other", LOG_GROUP]


async def test_db_rows_outside_window_or_without_time_are_flagged():
    old = NOW - timedelta(days=30)
    db = _FakeDbService(
        _db_ok(
            [{"table": "public.orders", "column": "order_id",
              "rows": [{"order_id": "R-1", "updated_at": old}, {"order_id": "R-1", "status": "paid"}]}],
            note="matches only in historical schemas",
        )
    )
    service, _, _ = _build(db=db)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["db"], db_id_type="order_id")

    assert result["ok"] is True
    assert len(result["data"]["timeline"]) == 1
    assert result["data"]["timeline"][0]["in_window"] is False
    assert len(result["data"]["undated"]) == 1
    assert result["data"]["undated"][0]["in_window"] is None
    assert any("not filtered by the time window" in n for n in result["data"]["notes"])
    assert "matches only in historical schemas" in result["data"]["notes"]


async def test_one_failing_source_does_not_fail_the_call():
    service, _, _ = _build(
        cw_rows=[{"@timestamp": _cw_time(NOW - timedelta(minutes=5)), "@message": "hi"}],
        db=_FakeDbService(exc=RuntimeError("boom")),
    )
    start, end = _window()

    result = await service.trace_request("R-1", start, end, db_id_type="order_id")

    assert result["ok"] is True
    sources = result["data"]["sources"]
    assert sources["db"]["status"] == "error"
    assert sources["db"]["error"]["rule"] == "source_failed"
    assert "boom" not in sources["db"]["error"]["message"]  # no raw exception text
    assert sources["cloudwatch"]["status"] == "ok"
    assert len(result["data"]["timeline"]) == 1


async def test_slow_source_is_reported_as_timeout(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRACE_SOURCE_TIMEOUT_S", "0.05")
    get_settings.cache_clear()
    service, _, _ = _build(db=_FakeDbService(_db_ok([]), delay=1))
    start, end = _window()

    result = await service.trace_request("R-1", start, end, db_id_type="order_id")

    assert result["ok"] is True
    assert result["data"]["sources"]["db"]["status"] == "timeout"
    assert result["data"]["sources"]["db"]["error"]["rule"] == "source_timeout"


async def test_guardrail_error_from_a_source_is_passed_through():
    service, _, _ = _build()
    start, end = _window()

    result = await service.trace_request("R-1", start, end, nr_field="bad field!")

    assert result["ok"] is True
    assert result["data"]["sources"]["newrelic"]["status"] == "error"
    assert result["data"]["sources"]["newrelic"]["error"]["rule"] == "invalid_field_name"


async def test_all_sources_failing_returns_error():
    async def failing_nrql(query, settings):
        raise RuntimeError("down")

    service, _, _ = _build(nr_fn=failing_nrql, db=_FakeDbService(exc=RuntimeError("down")))
    start, end = _window()

    result = await service.trace_request(
        "R-1", start, end, sources=["newrelic", "db"], db_id_type="order_id"
    )

    assert result["ok"] is False
    assert result["error"]["rule"] == "all_sources_failed"
    assert result["meta"]["sources"]["cloudwatch"]["status"] == "skipped"


async def test_unconfigured_sources_are_skipped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NEW_RELIC_ACCOUNT_ID", "")  # beats any value in a local .env
    get_settings.cache_clear()
    service, _, _ = _build()
    start, end = _window()

    result = await service.trace_request("R-1", start, end)

    assert result["ok"] is True
    sources = result["data"]["sources"]
    assert sources["newrelic"]["status"] == "skipped"
    assert sources["db"]["status"] == "skipped"
    assert "db_id_type" in sources["db"]["reason"]
    assert sources["cloudwatch"]["status"] == "ok"


class _FakeDatadogLogs:
    def __init__(self, page: EventPage):
        self.page = page
        self.calls: list[tuple] = []

    async def search_logs(self, *args):
        self.calls.append(args)
        return self.page


@pytest.fixture
def _datadog_configured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DD_API_KEY", "k")
    monkeypatch.setenv("DD_APP_KEY", "k")
    get_settings.cache_clear()


@pytest.mark.usefixtures("_datadog_configured")
async def test_datadog_logs_join_the_timeline():
    t = NOW - timedelta(minutes=5)
    event = {"attributes": {"timestamp": t.isoformat(), "service": "checkout", "message": "card declined"}}
    client = _FakeDatadogLogs(EventPage([event], has_more=True, status="done"))
    service, _, _ = _build(dd_client=client)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["datadog"], dd_field="@order.id")

    [entry] = result["data"]["timeline"]
    assert (entry["source"], entry["origin"], entry["summary"]) == ("datadog", "checkout", "card declined")
    assert entry["in_window"] is True
    status = result["data"]["sources"]["datadog"]
    assert status["status"] == "ok"
    assert status["executed_query"] == '@order.id:"R-1"'
    assert status["extra"] == {"truncated": True, "partial": False}
    assert any("More events match" in n for n in result["data"]["notes"])
    assert client.calls[0][0] == '@order.id:"R-1"'
    assert client.calls[0][4] == "timestamp"  # oldest first, like the timeline


@pytest.mark.usefixtures("_datadog_configured")
@pytest.mark.parametrize("timed_out", [True, False])
async def test_empty_datadog_result_is_noted_only_when_it_timed_out(timed_out):
    client = _FakeDatadogLogs(EventPage([], status="timeout" if timed_out else "done"))
    service, _, _ = _build(dd_client=client)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["datadog"])

    assert result["data"]["sources"]["datadog"]["extra"]["partial"] is timed_out
    assert any("timed out" in n for n in result["data"]["notes"]) is timed_out


@pytest.mark.usefixtures("_datadog_configured")
async def test_datadog_events_cut_by_the_budget_are_noted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DD_MAX_RESPONSE_BYTES", "50")
    get_settings.cache_clear()
    client = _FakeDatadogLogs(EventPage([{"attributes": {"message": "x" * 100}}], status="done"))
    service, _, _ = _build(dd_client=client)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["datadog"])

    assert result["data"]["sources"]["datadog"]["extra"]["truncated"] is True
    assert any("Response capped" in n for n in result["data"]["notes"])


@pytest.mark.parametrize(
    ("configured", "sources", "rejected"),
    [(False, None, False), (True, ["cloudwatch"], False), (True, None, True), (True, ["datadog"], True)],
)
async def test_datadog_window_limit_applies_only_when_datadog_is_searched(
    monkeypatch: pytest.MonkeyPatch, configured, sources, rejected
):
    monkeypatch.setenv("CW_MAX_WINDOW_HOURS", "720")
    monkeypatch.setenv("NR_MAX_WINDOW_HOURS", "720")
    monkeypatch.setenv("DD_MAX_WINDOW_HOURS", "168")
    if configured:
        monkeypatch.setenv("DD_API_KEY", "k")
        monkeypatch.setenv("DD_APP_KEY", "k")
    get_settings.cache_clear()
    service, _, _ = _build(dd_client=_FakeDatadogLogs(EventPage([], status="done")))

    result = await service.trace_request("R-1", _iso(NOW - timedelta(days=19)), _iso(NOW), sources=sources)

    if rejected:
        assert result["error"]["rule"] == "window_too_large"
    else:
        assert result["ok"] is True


@pytest.mark.usefixtures("_datadog_configured")
async def test_datadog_uses_the_default_field_and_rejects_a_bad_one():
    client = _FakeDatadogLogs(EventPage([], status="done"))
    service, _, _ = _build(dd_client=client)
    start, end = _window()

    await service.trace_request("R-1", start, end, sources=["datadog"])
    assert client.calls[0][0] == '@requestId:"R-1"'

    result = await service.trace_request("R-1", start, end, sources=["datadog", "cloudwatch"], dd_field="x OR *")
    assert result["data"]["sources"]["datadog"]["error"]["rule"] == "invalid_field_name"
    assert len(client.calls) == 1


async def test_nothing_searchable_returns_error():
    service, _, _ = _build()
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["db"])

    assert result["ok"] is False
    assert result["error"]["rule"] == "no_sources_available"


async def test_limit_truncates_earliest_first():
    rows = [
        {"@timestamp": _cw_time(NOW - timedelta(minutes=m)), "@message": f"m{m}"} for m in (1, 2, 3, 4)
    ]
    service, _, _ = _build(cw_rows=rows)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["cloudwatch"], limit=2)

    assert result["meta"]["truncated"] is True
    assert [e["summary"] for e in result["data"]["timeline"]] == ["m4", "m3"]
    assert any("Returned 2 of 4" in n for n in result["data"]["notes"])


async def test_old_db_rows_do_not_push_in_window_logs_out():
    old = NOW - timedelta(days=30)
    db = _FakeDbService(
        _db_ok([{"table": "public.orders", "column": "order_id",
                 "rows": [{"order_id": "R-1", "created_at": old - timedelta(days=d)} for d in range(5)]}])
    )
    service, _, _ = _build(
        cw_rows=[{"@timestamp": _cw_time(NOW - timedelta(minutes=m)), "@message": f"m{m}"} for m in (1, 2)],
        db=db,
    )
    start, end = _window()

    result = await service.trace_request(
        "R-1", start, end, sources=["cloudwatch", "db"], db_id_type="order_id", limit=3
    )

    timeline = result["data"]["timeline"]
    assert [e["source"] for e in timeline] == ["db", "cloudwatch", "cloudwatch"]  # still oldest first
    assert timeline[0]["timestamp"] == _iso(old)  # the DB row closest to the window
    assert result["meta"]["truncated"] is True
    note = next(n for n in result["data"]["notes"] if n.startswith("Returned"))
    assert "Returned 3 of 7" in note
    assert "db_search_by_identifier" in note
    assert "Narrow the window" not in note
    assert db.limits == [3]


async def test_db_executed_sql_is_reported():
    sql = 'SELECT * FROM "public"."orders" WHERE "order_id" = :identifier ORDER BY "created_at" DESC'
    db = _FakeDbService(
        _db_ok([{"table": "public.orders", "column": "order_id", "executed_sql": sql,
                 "rows": [{"order_id": "R-1", "created_at": NOW}]}])
    )
    service, _, _ = _build(db=db)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["db"], db_id_type="order_id")

    assert result["data"]["sources"]["db"]["executed_query"] == sql


async def test_failed_and_timed_out_sources_still_report_their_query(monkeypatch: pytest.MonkeyPatch):
    async def failing_nrql(query, settings):
        raise RuntimeError("down")

    service, _, _ = _build(nr_fn=failing_nrql)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["cloudwatch", "newrelic"])

    sources = result["data"]["sources"]
    assert sources["newrelic"]["status"] == "error"
    assert "WHERE `requestId` = 'R-1'" in sources["newrelic"]["executed_query"]


async def test_cloudwatch_query_still_running_after_polling_is_stopped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CW_POLL_MAX_WAIT_S", "0")
    get_settings.cache_clear()
    cw_client = _FakeInsightsClient([], status="Running")
    service, _, _ = _build(cw_client=cw_client)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["cloudwatch"])

    status = result["data"]["sources"]["cloudwatch"]
    assert status["status"] == "running"
    assert status["extra"]["query_id"] == "q-1"
    assert 'filter requestId = "R-1"' in status["executed_query"]
    assert cw_client.stopped == ["q-1"]


async def test_cloudwatch_timeout_stops_the_insights_query(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRACE_SOURCE_TIMEOUT_S", "0.05")
    monkeypatch.setenv("CW_POLL_MAX_WAIT_S", "60")
    get_settings.cache_clear()
    cw_client = _FakeInsightsClient([], status="Running")
    service, _, _ = _build(cw_client=cw_client)
    start, end = _window()

    result = await service.trace_request("R-1", start, end, sources=["cloudwatch", "newrelic"])

    status = result["data"]["sources"]["cloudwatch"]
    assert status["status"] == "timeout"
    assert "stopped" in status["error"]["message"]
    assert 'filter requestId = "R-1"' in status["executed_query"]
    for _ in range(100):  # the poll thread wakes as soon as it's cancelled
        if cw_client.stopped:
            break
        await asyncio.sleep(0.02)
    assert cw_client.stopped == ["q-1"]


@pytest.mark.parametrize(
    ("kwargs", "rule"),
    [
        ({"value": "  "}, "empty_value"),
        ({"value": "R-1", "sources": ["splunk"]}, "unknown_source"),
        ({"value": "R-1", "start": _iso(NOW - timedelta(days=30)), "end": _iso(NOW)}, "window_too_large"),
    ],
)
async def test_invalid_input_is_rejected(kwargs, rule):
    service, _, _ = _build()
    result = await service.trace_request(**kwargs)
    assert result["ok"] is False
    assert result["error"]["rule"] == rule


# New Relic trace query building


async def test_nr_get_trace_events_escapes_value_and_bounds_window():
    queries: list[str] = []

    async def fake_run_nrql(query, settings):
        queries.append(query)
        return {"results": [], "metadata": {}}

    service = NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql)
    since, until = NOW - timedelta(hours=1), NOW

    result = await service.get_trace_events("Log", "trace.id", "it's", since, until, limit=50)

    assert result["ok"] is True
    assert "`trace.id` = 'it\\'s'" in queries[0]
    assert f"SINCE {int(since.timestamp() * 1000)} UNTIL {int(until.timestamp() * 1000)}" in queries[0]
    assert queries[0].endswith("LIMIT 50")


async def test_nr_get_trace_events_rejects_bad_event_type():
    service = NewRelicService(get_settings())
    result = await service.get_trace_events("Log; x", "f", "v", NOW - timedelta(hours=1), NOW)
    assert result["error"]["rule"] == "invalid_event_type"


def test_nrql_literal_cannot_break_out():
    literal = build_nrql_string_literal("x' OR 1=1 SINCE 1 year ago --\\")
    query = f"SELECT * FROM Log WHERE `f` = '{literal}' SINCE 1 hours ago"
    # The whole value stays inside one literal, so the window check still sees the real SINCE.
    assert validate_nrql(query, 100).endswith("LIMIT 100")


def test_nrql_literal_rejects_newlines():
    with pytest.raises(NewRelicGuardrailError) as exc:
        build_nrql_string_literal("a\nSINCE 1 year ago")
    assert exc.value.rule == "invalid_trace_value"


@pytest.mark.parametrize("name", ["a b", "a`b", "1abc", "", "a;b"])
def test_attribute_name_rejects_unsafe_names(name):
    with pytest.raises(NewRelicGuardrailError):
        validate_attribute_name(name)


class _StaticSource:
    """A made-up extra source, to show new sources plug in without changing TraceService."""

    name = "static"

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def skip_reason(self, request):
        return None

    def planned_query(self, request):
        return "static lookup"

    def start(self, request):
        async def run():
            return {"ok": True, "data": {"rows": self.rows}, "meta": {}}

        return TraceJob(run())

    def collect(self, response, request):
        events = [
            timeline_event(self.name, "static", row["ts"], row["msg"], row, request)
            for row in response["data"]["rows"]
        ]
        return SourceResult(SourceStatus(status="ok", row_count=len(events)), events)


async def test_a_new_source_plugs_in_without_changing_trace_service():
    t = NOW - timedelta(minutes=5)
    service = TraceService(get_settings(), [_StaticSource([{"ts": t.isoformat(), "msg": "hello"}])])
    start, end = _window()

    result = await service.trace_request("R-1", start, end)

    assert result["ok"] is True
    assert [e["source"] for e in result["data"]["timeline"]] == ["static"]
    assert result["data"]["sources"]["static"]["executed_query"] == "static lookup"


async def test_unknown_source_lists_registered_sources():
    service = TraceService(get_settings(), [_StaticSource([])])
    result = await service.trace_request("R-1", sources=["cloudwatch"])
    assert result["error"]["rule"] == "unknown_source"
    assert result["error"]["allowed"] == ["static"]


def test_duplicate_source_names_are_rejected():
    with pytest.raises(ValueError, match="Duplicate"):
        TraceService(get_settings(), [_StaticSource([]), _StaticSource([])])
