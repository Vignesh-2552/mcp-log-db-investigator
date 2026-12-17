"""Catalog calls use the engine from the injected engine_factory, and nothing
below the service caches catalog results (architecture-issues A3, A4, A7)."""

from opsinsight.core.config import Settings
from opsinsight.core.response_cache import NULL_CACHE
from opsinsight.integrations.database import introspect
from opsinsight.integrations.database.models import TableSummary
from opsinsight.service.database_service import DatabaseService


async def test_catalog_receives_the_engine_from_engine_factory():
    sentinel = object()
    seen: list[object] = []

    class _Catalog:
        async def list_tables(self, schema, settings=None, engine=None):
            seen.append(engine)
            return []

    svc = DatabaseService(Settings(), engine_factory=lambda s: sentinel, catalog=_Catalog())
    await svc.list_tables()

    assert seen == [sentinel]


async def test_introspect_does_not_cache_catalog_lookups():
    """CACHE_BACKEND=none (NULL_CACHE) means every call reaches the engine."""
    calls = 0

    class _Result:
        def mappings(self):
            return self

        def all(self):
            return [{"schema": "public", "name": "t", "estimate": 1, "comment": None}]

    class _Conn:
        async def execute(self, *a, **k):
            nonlocal calls
            calls += 1
            return _Result()

    class _Engine:
        def connect(self):
            conn = _Conn()

            class _Ctx:
                async def __aenter__(self_):
                    return conn

                async def __aexit__(self_, *exc):
                    return False

            return _Ctx()

    svc = DatabaseService(Settings(), engine_factory=lambda s: _Engine(), cache=NULL_CACHE)
    first = await svc.list_tables()
    await svc.list_tables()

    assert first["data"]["tables"] == [TableSummary("public.t", 1, None).to_dict()]
    assert calls == 2


def test_introspect_has_no_module_level_ttl_cache():
    assert not hasattr(introspect._list_tables_cached, "cache_clear")
    assert not hasattr(introspect._find_tables_with_column, "cache_clear")
