import json
from datetime import UTC, datetime, timedelta

import pytest

from opsinsight.core.config import get_settings
from opsinsight.service.cloudwatch_logs_service import CloudWatchLogsService

LOG_GROUP = "/aws/ecs/test-svc"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLOUDWATCH_ALLOWED_LOG_GROUP", LOG_GROUP)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _FakeLogsClient:
    """Fakes filter_log_events: returns error_events when a filterPattern is
    supplied (the error-boost call), otherwise random_events."""

    def __init__(self, random_events, error_events=None):
        self.random_events = random_events
        self.error_events = error_events or []
        self.calls: list[dict] = []

    def filter_log_events(self, **kwargs):
        self.calls.append(kwargs)
        if "filterPattern" in kwargs:
            return {"events": self.error_events}
        return {"events": self.random_events}


def _event(event_id: str, obj: dict) -> dict:
    return {"eventId": event_id, "message": json.dumps(obj)}


def _service_with_logs_client(fake_client) -> CloudWatchLogsService:
    return CloudWatchLogsService(get_settings(), logs_client_factory=lambda settings: fake_client)


def test_describe_log_fields_clusters_by_shape():
    random_events = [
        _event(f"r{i}", {"level": "info", "method": "GET", "referer": "x"}) for i in range(3)
    ] + [_event("r-err", {"message": {"user": {"id": "u1"}}})]
    error_events = [_event("e1", {"message": {"user": {"id": "u2"}, "errors": [{"path": "x"}]}})]
    fake_client = _FakeLogsClient(random_events, error_events)
    service = _service_with_logs_client(fake_client)

    result = service.describe_log_fields(LOG_GROUP)

    assert result["ok"] is True
    shapes = result["data"]["shapes"]
    assert len(shapes) == 2
    # Larger cluster (the access-log shape, 3 rows) sorts first.
    access_shape = shapes[0]
    assert access_shape["row_count"] == 3
    assert sorted(access_shape["top_level_keys"]) == ["level", "method", "referer"]
    assert access_shape["sample_composition"] == {"random": 3, "error_boosted": 0}

    error_shape = shapes[1]
    assert error_shape["row_count"] == 2
    assert error_shape["sample_composition"] == {"random": 1, "error_boosted": 1}
    field_names = {f["field"] for f in error_shape["fields"]}
    assert "message.user.id" in field_names
    assert "message.errors[].path" in field_names

    assert result["data"]["sample_composition"] == {"random": 4, "error_boosted": 1}
    assert result["meta"]["shape_count"] == 2


def test_describe_log_fields_flags_correlation_id_candidates():
    events = [_event("r1", {"trace_id": "abc", "level": "info"})]
    service = _service_with_logs_client(_FakeLogsClient(events))

    result = service.describe_log_fields(LOG_GROUP)

    assert result["data"]["shapes"][0]["correlation_id_candidates"] == ["trace_id"]


def test_describe_log_fields_empty_sample_note():
    service = _service_with_logs_client(_FakeLogsClient([{"eventId": "r1", "message": "not json"}]))

    result = service.describe_log_fields(LOG_GROUP)

    assert result["data"]["shapes"] == []
    assert result["data"]["note"] is not None


class _FakeInsightsClient:
    def __init__(self, results, bytes_scanned, status="Complete", records_matched=None):
        self.results = results
        self.bytes_scanned = bytes_scanned
        self.status = status
        self.records_matched = records_matched
        self.stopped = False

    def start_query(self, **kwargs):
        return {"queryId": "q-1"}

    def get_query_results(self, queryId):
        return {
            "status": self.status,
            "results": self.results,
            "statistics": {"bytesScanned": self.bytes_scanned, "recordsMatched": self.records_matched},
        }

    def stop_query(self, queryId):
        self.stopped = True


def _window():
    end = datetime.now(UTC)
    start = end - timedelta(hours=1)
    return start.isoformat(), end.isoformat()


def test_run_insights_query_strips_ptr_by_default():
    results = [[{"field": "@ptr", "value": "opaque"}, {"field": "@timestamp", "value": "t1"}]]
    service = _service_with_logs_client(_FakeInsightsClient(results, bytes_scanned=100))
    start, end = _window()

    result = service.run_insights_query([LOG_GROUP], "fields @timestamp", start, end, 100, False)

    assert result["ok"] is True
    assert result["data"]["rows"] == [{"@timestamp": "t1"}]
    assert result["data"]["ptr_included"] is False


def test_run_insights_query_keeps_ptr_when_requested():
    results = [[{"field": "@ptr", "value": "opaque"}, {"field": "@timestamp", "value": "t1"}]]
    service = _service_with_logs_client(_FakeInsightsClient(results, bytes_scanned=100))
    start, end = _window()

    result = service.run_insights_query([LOG_GROUP], "fields @timestamp", start, end, 100, True)

    assert result["data"]["rows"] == [{"@ptr": "opaque", "@timestamp": "t1"}]
    assert result["data"]["ptr_included"] is True


def test_run_insights_query_ceiling_exceeded_suggests_window(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CW_MAX_BYTES_SCANNED", "5000000000")
    get_settings.cache_clear()
    service = _service_with_logs_client(
        _FakeInsightsClient(results=[], bytes_scanned=10_000_000_000)
    )
    start, end = _window()

    result = service.run_insights_query([LOG_GROUP], "fields @timestamp", start, end, 100, False)

    assert result["ok"] is False
    assert result["error"]["rule"] == "bytes_scanned_ceiling_exceeded"
    assert result["meta"]["suggested_max_window_seconds"] > 0
    assert "suggested_max_window_seconds" not in result["error"]  # lives in meta, not the error payload
    assert str(result["meta"]["suggested_max_window_seconds"]) in result["error"]["detail"]


@pytest.mark.parametrize(
    ("bytes_scanned", "ceiling", "window_seconds", "expected_max"),
    [
        (10_000_000_000, 5_000_000_000, 3600, 1440),  # scan_rate ~2.78MB/s -> ~1440s at 80% margin
    ],
)
def test_suggest_window_seconds_formula(bytes_scanned, ceiling, window_seconds, expected_max):
    start = datetime.now(UTC)
    end = start + timedelta(seconds=window_seconds)
    suggestion = CloudWatchLogsService._suggest_window_seconds(bytes_scanned, ceiling, start, end)
    assert suggestion == expected_max


def test_suggest_window_seconds_returns_none_for_degenerate_input():
    now = datetime.now(UTC)
    assert CloudWatchLogsService._suggest_window_seconds(0, 5000, now, now + timedelta(hours=1)) is None
    assert CloudWatchLogsService._suggest_window_seconds(100, 5000, now, now) is None


def test_get_trace_events_rejects_invalid_field():
    service = CloudWatchLogsService(get_settings())
    start, end = _window()
    result = service.get_trace_events(LOG_GROUP, "bad field!", "x", start, end)
    assert result["ok"] is False
    assert result["error"]["rule"] == "invalid_field_name"


def test_get_trace_events_rejects_newline_in_value():
    service = CloudWatchLogsService(get_settings())
    start, end = _window()
    result = service.get_trace_events(LOG_GROUP, "trace_id", "line1\nline2", start, end)
    assert result["ok"] is False
    assert result["error"]["rule"] == "invalid_trace_value"


def test_get_trace_events_builds_and_executes_query():
    results = [[{"field": "@timestamp", "value": "t1"}]]
    service = _service_with_logs_client(_FakeInsightsClient(results, bytes_scanned=10))
    start, end = _window()

    result = service.get_trace_events(LOG_GROUP, "trace_id", 'has "quote', start, end)

    assert result["ok"] is True
    assert result["data"]["field"] == "trace_id"
    assert result["data"]["value"] == 'has "quote'
    assert 'filter trace_id = "has \\"quote"' in result["data"]["executed_query"]
    assert result["data"]["rows"] == [{"@timestamp": "t1"}]


def test_logs_client_is_cached_per_credential_set(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import Mock

    from opsinsight.core.config import Settings
    from opsinsight.integrations.cloudwatch import client as client_module

    monkeypatch.setattr(client_module, "_session", lambda settings: Mock())
    client_module.reset_clients()
    mumbai = Settings(_env_file=None, cloudwatch_region="ap-south-1")
    virginia = Settings(_env_file=None, cloudwatch_region="us-east-1")

    assert client_module.get_logs_client(mumbai) is client_module.get_logs_client(mumbai)
    assert client_module.get_logs_client(mumbai) is not client_module.get_logs_client(virginia)
    assert client_module.get_logs_client(mumbai) is not client_module.get_metrics_client(mumbai)
    client_module.reset_clients()


@pytest.mark.parametrize(
    "query",
    [
        "SOURCE logGroups(namePrefix: ['/aws/lambda']) | fields @message",
        "  source logGroups(class: 'STANDARD') | fields @message",
        "# comment\nSOURCE logGroups() | fields @message",
    ],
)
def test_run_insights_query_rejects_source_command(query):
    client = _FakeInsightsClient(results=[], bytes_scanned=0)
    service = _service_with_logs_client(client)
    start, end = _window()

    result = service.run_insights_query([LOG_GROUP], query, start, end, 100, False)

    assert result["ok"] is False
    assert result["error"]["rule"] == "source_command_not_allowed"


def test_run_insights_query_allows_source_word_inside_filter():
    client = _FakeInsightsClient(results=[], bytes_scanned=0)
    service = _service_with_logs_client(client)
    start, end = _window()

    result = service.run_insights_query(
        [LOG_GROUP], "fields @message | filter @message like /SOURCE/", start, end, 100, False
    )

    assert result["ok"] is True


def test_run_insights_query_masks_sensitive_field_names():
    results = [[{"field": "api_key", "value": "live-123"}, {"field": "msg", "value": "password=hunter2"}]]
    service = _service_with_logs_client(_FakeInsightsClient(results, bytes_scanned=1))
    start, end = _window()

    rows = service.run_insights_query([LOG_GROUP], "fields api_key, msg", start, end, 100, False)["data"]["rows"]

    assert rows == [{"api_key": "[REDACTED]", "msg": "password=[REDACTED_SECRET]"}]


def test_list_log_groups_with_no_allowlist_enumerates_nothing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CLOUDWATCH_ALLOWED_LOG_GROUP", raising=False)
    monkeypatch.setenv("CLOUDWATCH_ALLOWED_LOG_GROUP", "")
    get_settings.cache_clear()

    def _factory(settings):
        raise AssertionError("must not call AWS when no log group is allowed")

    result = CloudWatchLogsService(get_settings(), logs_client_factory=_factory).list_log_groups()

    assert result["ok"] is True
    assert result["data"]["log_groups"] == []
    assert result["data"]["note"]


def test_query_still_running_after_polling_is_stopped(monkeypatch: pytest.MonkeyPatch):
    """No tool can resume a query_id, so a query left running would keep
    scanning past the bytes ceiling. It must be stopped, not handed back."""
    monkeypatch.setenv("CW_POLL_MAX_WAIT_S", "0")
    get_settings.cache_clear()
    client = _FakeInsightsClient([], bytes_scanned=10, status="Running")
    start, end = _window()

    result = _service_with_logs_client(client).run_insights_query([LOG_GROUP], "fields @message", start, end, 10, False)

    assert result["ok"] is True
    assert result["data"]["status"] == "Stopped"
    assert client.stopped is True


class _GrowingScanClient(_FakeInsightsClient):
    """Still running, scanning more bytes on every poll."""

    def __init__(self):
        super().__init__([], bytes_scanned=0, status="Running")
        self.polls = 0

    def get_query_results(self, queryId):
        self.polls += 1
        self.bytes_scanned = self.polls * 1000
        return super().get_query_results(queryId)


def test_bytes_ceiling_aborts_mid_poll(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CW_MAX_BYTES_SCANNED", "1500")
    monkeypatch.setenv("CW_POLL_MAX_WAIT_S", "600")
    get_settings.cache_clear()
    client = _GrowingScanClient()
    service = _service_with_logs_client(client)
    start, end = _window()
    monkeypatch.setattr("opsinsight.service.cloudwatch_logs_service.time.sleep", lambda s: None)

    result = service.run_insights_query([LOG_GROUP], "fields @message", start, end, 10, False)

    assert result["error"]["rule"] == "bytes_scanned_ceiling_exceeded"
    assert client.polls == 2  # stopped as soon as the ceiling was crossed, not after 600s
    assert client.stopped is True


def test_insights_rows_are_capped_to_response_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CW_MAX_RESPONSE_BYTES", "1000")
    get_settings.cache_clear()
    results = [[{"field": "@message", "value": "x" * 200}] for _ in range(50)]
    start, end = _window()

    result = _service_with_logs_client(_FakeInsightsClient(results, 100)).run_insights_query(
        [LOG_GROUP], "fields @message", start, end, 100, False
    )

    assert 0 < result["meta"]["row_count"] < 50
    assert result["meta"]["truncated"] is True


class _PagedFilterClient:
    """First page empty with a nextToken, as AWS returns while scanning streams."""

    def __init__(self):
        self.calls: list[dict] = []

    def filter_log_events(self, **kwargs):
        self.calls.append(kwargs)
        if "nextToken" not in kwargs:
            return {"events": [], "nextToken": "t1"}
        return {"events": [{"timestamp": 1, "message": "boom", "logStreamName": "s"}]}


def test_filter_events_follows_next_token_past_an_empty_page():
    client = _PagedFilterClient()

    result = _service_with_logs_client(client).filter_events(LOG_GROUP, "boom", 30)

    assert result["data"]["event_count"] == 1
    assert client.calls[1]["nextToken"] == "t1"


def test_describe_log_fields_caps_the_example_event():
    class FakeLogs:
        def filter_log_events(self, **kwargs):
            return {"events": [{"eventId": "1", "message": json.dumps({"note": "n " * 10_000})}]}

    service = CloudWatchLogsService(
        get_settings(), logs_client_factory=lambda s: FakeLogs()
    )

    response = service.describe_log_fields(LOG_GROUP)

    assert len(response["data"]["shapes"][0]["example_event"]) < 4200
    assert response["meta"]["truncated"] is False


def test_run_insights_query_stops_query_on_poll_boto_error():
    from botocore.exceptions import ClientError

    poll_error = ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "GetQueryResults")
    stop_error = ClientError({"Error": {"Code": "InvalidParameterException", "Message": "Already stopped"}}, "StopQuery")

    class FakeLogs:
        def __init__(self, fail_stop: bool = False):
            self.stopped: list[str] = []
            self._fail_stop = fail_stop

        def start_query(self, **kwargs):
            return {"queryId": "qid-err-1"}

        def get_query_results(self, **kwargs):
            raise poll_error

        def stop_query(self, **kwargs):
            self.stopped.append(kwargs["queryId"])
            if self._fail_stop:
                raise stop_error

    client = FakeLogs()
    resp = _service_with_logs_client(client).run_insights_query([LOG_GROUP], "fields @message", "", "", 200, False)
    assert resp["ok"] is False
    assert resp["error"]["rule"] == "aws_error"
    assert "ThrottlingException" in resp["error"]["detail"]
    assert client.stopped == ["qid-err-1"]

    failing_stop_client = FakeLogs(fail_stop=True)
    resp2 = _service_with_logs_client(failing_stop_client).run_insights_query(
        [LOG_GROUP], "fields @message", "", "", 200, False
    )
    assert resp2["ok"] is False
    assert "ThrottlingException" in resp2["error"]["detail"]
    assert failing_stop_client.stopped == ["qid-err-1"]
