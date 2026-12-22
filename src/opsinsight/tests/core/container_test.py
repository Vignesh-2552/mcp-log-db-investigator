import pytest

from opsinsight.core.config import Settings, get_settings
from opsinsight.core.container import Container, get_container, reset_container
from opsinsight.service.cloudwatch_logs_service import CloudWatchLogsService
from opsinsight.service.cloudwatch_metrics_service import CloudWatchMetricsService
from opsinsight.service.database_service import DatabaseService
from opsinsight.service.datadog_service import DatadogService
from opsinsight.service.newrelic_service import NewRelicService


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch):
    reset_container()
    get_settings.cache_clear()
    yield
    reset_container()
    get_settings.cache_clear()


def test_get_container_returns_same_instance_across_calls():
    assert get_container() is get_container()


def test_reset_container_forces_a_fresh_container():
    first = get_container()
    reset_container()
    second = get_container()
    assert first is not second


def test_container_caches_each_service_instance():
    container = Container()
    assert container.database_service is container.database_service
    assert container.cloudwatch_logs_service is container.cloudwatch_logs_service
    assert container.cloudwatch_metrics_service is container.cloudwatch_metrics_service
    assert container.newrelic_service is container.newrelic_service
    assert container.datadog_service is container.datadog_service


def test_container_builds_the_expected_service_types():
    container = Container()
    assert isinstance(container.database_service, DatabaseService)
    assert isinstance(container.cloudwatch_logs_service, CloudWatchLogsService)
    assert isinstance(container.cloudwatch_metrics_service, CloudWatchMetricsService)
    assert isinstance(container.newrelic_service, NewRelicService)
    assert isinstance(container.datadog_service, DatadogService)


def test_container_uses_get_settings_by_default():
    container = Container()
    assert container.settings is get_settings()


def test_container_accepts_settings_override():
    custom = Settings(db_url="postgresql+asyncpg://example/test")
    container = Container(settings=custom)
    assert container.settings is custom
    assert container.database_service.settings is custom


def test_container_accepts_a_pre_built_service():
    fake_nr_service = NewRelicService(get_settings())
    container = Container(newrelic_service=fake_nr_service)
    assert container.newrelic_service is fake_nr_service


def test_services_share_one_response_cache():
    from opsinsight.core.config import Settings
    from opsinsight.core.container import Container

    container = Container(settings=Settings(cache_backend="memory"))

    assert container.response_cache.backend_name == "memory"
    assert container.database_service._cache is container.response_cache
    assert container.cloudwatch_logs_service._cache is container.response_cache
    assert container.newrelic_service._cache is container.response_cache
    assert container.datadog_service._cache is container.response_cache


def test_cache_backend_none_disables_caching():
    from opsinsight.core.config import Settings
    from opsinsight.core.container import Container

    assert Container(settings=Settings(cache_backend="none")).response_cache.enabled is False
