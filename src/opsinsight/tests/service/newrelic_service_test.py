import pytest

from opsinsight.core.config import get_settings
from opsinsight.service.newrelic_service import NewRelicService


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NEW_RELIC_API_KEY", "test-key")
    monkeypatch.setenv("NEW_RELIC_ACCOUNT_ID", "123")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_list_event_types_returns_sorted_unique_names():
    async def fake_run_nrql(query, settings):
        assert query.startswith("SHOW EVENT TYPES")
        return {
            "results": [{"eventType": "Transaction"}, {"eventType": "Log"}, {"eventType": "Log"}],
            "metadata": {},
        }

    service = NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql)

    result = await service.list_event_types()

    assert result["ok"] is True
    assert result["data"]["event_types"] == ["Log", "Transaction"]
    assert result["data"]["note"] is None
    assert result["meta"]["event_type_count"] == 2


async def test_list_event_types_notes_empty_result():
    async def fake_run_nrql(query, settings):
        return {"results": [], "metadata": {}}

    service = NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql)

    result = await service.list_event_types(hours=6)

    assert result["ok"] is True
    assert result["data"]["event_types"] == []
    assert result["data"]["note"] is not None


async def test_describe_log_fields_rejects_invalid_event_type():
    service = NewRelicService(get_settings())
    result = await service.describe_log_fields(event_type="Log; DROP")
    assert result["ok"] is False
    assert result["error"]["rule"] == "invalid_event_type"


async def test_describe_log_fields_returns_keyset_and_correlation_candidates():
    async def fake_run_nrql(query, settings):
        assert "keyset()" in query
        assert "FROM Log" in query
        return {
            "results": [{"keyset": ["message", "level", "trace.id", "span.id", "service"]}],
            "metadata": {},
        }

    service = NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql)

    result = await service.describe_log_fields()

    assert result["ok"] is True
    assert result["data"]["fields"] == ["level", "message", "service", "span.id", "trace.id"]
    assert result["data"]["correlation_id_candidates"] == ["span.id", "trace.id"]
    assert result["data"]["note"] is None


async def test_describe_log_fields_notes_empty_result():
    async def fake_run_nrql(query, settings):
        return {"results": [], "metadata": {}}

    service = NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql)

    result = await service.describe_log_fields(event_type="Transaction", hours=6)

    assert result["ok"] is True
    assert result["data"]["fields"] == []
    assert result["data"]["note"] is not None


@pytest.mark.parametrize("account_id", ["CHANGE_ME", "12a4", " "])
async def test_non_numeric_account_id_returns_structured_error(monkeypatch, account_id):
    # Uses the real NerdGraph client: the check must fire before any network call.
    monkeypatch.setenv("NEW_RELIC_ACCOUNT_ID", account_id)
    get_settings.cache_clear()

    result = await NewRelicService(get_settings()).list_event_types()

    assert result["ok"] is False
    assert result["error"]["rule"] == "invalid_account_id"


async def test_placeholder_account_id_is_named_in_error(monkeypatch):
    monkeypatch.setenv("NEW_RELIC_ACCOUNT_ID", "CHANGE_ME")
    get_settings.cache_clear()

    result = await NewRelicService(get_settings()).run_nrql_query("SELECT count(*) FROM Log SINCE 1 hour ago")

    assert result["error"]["rule"] == "invalid_account_id"
    assert "CHANGE_ME" in result["error"]["detail"]


async def test_run_nrql_query_caps_rows_to_response_budget(monkeypatch):
    monkeypatch.setenv("NR_MAX_RESPONSE_BYTES", "1000")
    get_settings.cache_clear()

    async def fake_run_nrql(query, settings):
        return {"results": [{"message": "x" * 200} for _ in range(50)], "metadata": {}}

    result = await NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql).run_nrql_query("SELECT * FROM Log")

    assert 0 < result["meta"]["row_count"] == result["data"]["row_count"] < 50
    assert result["meta"]["truncated"] is True


async def test_event_type_inventory_is_cached_but_nrql_is_not():
    from opsinsight.core.response_cache import MemoryBackend, ResponseCache

    queries = []

    async def fake_run_nrql(query, settings):
        queries.append(query)
        return {"results": [{"eventType": "Log"}], "metadata": {}}

    service = NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql, cache=ResponseCache(MemoryBackend()))

    await service.list_event_types()
    assert (await service.list_event_types())["meta"]["cache"] == "hit"
    await service.run_nrql_query("SELECT count(*) FROM Log")
    await service.run_nrql_query("SELECT count(*) FROM Log")

    assert len(queries) == 3


async def test_run_nrql_query_redacts_every_row_not_just_the_first():
    async def fake_run_nrql(query, settings):
        return {"results": [1, {"message": "mail jane.doe@example.com"}, "x jane.doe@example.com"], "metadata": {}}

    result = await NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql).run_nrql_query("SELECT * FROM Log")

    assert "jane.doe@example.com" not in str(result)
