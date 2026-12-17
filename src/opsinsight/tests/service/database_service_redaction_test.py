"""The service owns redaction: a catalog that forgets to mask must not leak
(architecture-issues A1, A2, A10)."""

from opsinsight.core.config import Settings
from opsinsight.integrations.database.models import (
    Column,
    IdentifierMatch,
    IdentifierSearchResult,
    SampleRowsResult,
    StoreCandidate,
    StoreResolutionResult,
    TableDescription,
)
from opsinsight.service.database_service import DatabaseService
from opsinsight.tests.service.database_service_test import _FakeEngine, _Result

EMAIL = "jane.doe@example.com"


class _LeakyCatalog:
    """Returns raw PII, as a catalog that skipped redact_rows would."""

    async def sample_rows(self, table, limit, settings, engine=None):
        return SampleRowsResult(table=table, columns=["email"], rows=[{"email": EMAIL}], row_count=1)

    async def search_by_identifier(self, identifier, id_type, settings, limit=None, engine=None):
        match = IdentifierMatch(
            table="public.t", column="c", source_type="live", rows=[{"email": EMAIL}], row_count=1
        )
        return IdentifierSearchResult(
            identifier=identifier, id_type=id_type, searched_tables=[], truncated=False,
            matches=[match], skipped=[], data_freshness_note=None,
        )

    async def resolve_store(self, name, settings, engine=None):
        cand = StoreCandidate("public.stores", "domain", 1, {"id": 1, "email": EMAIL})
        return StoreResolutionResult(
            name_or_domain=name, searched_columns=[], truncated=False, ambiguous=False,
            store_id=1, candidates=[cand], skipped=[], note=None,
        )

    async def describe_table(self, table, settings, engine=None):
        col = Column(name="c", type="text", nullable=True, default=f"'{EMAIL}'::text")
        return TableDescription(table=table, columns=[col], primary_key=[], foreign_keys=[], indexes=[])


def _svc(**kw) -> DatabaseService:
    return DatabaseService(Settings(**kw), catalog=_LeakyCatalog())


async def test_sample_rows_redacts_in_service():
    assert EMAIL not in str(await _svc().sample_rows("public.t"))


async def test_search_by_identifier_redacts_in_service():
    assert EMAIL not in str(await _svc().search_by_identifier("1", "order_id"))


async def test_resolve_store_redacts_in_service():
    assert EMAIL not in str(await _svc().resolve_store("shop"))


async def test_describe_table_redacts_column_default():
    assert EMAIL not in str(await _svc().describe_table("public.t"))


async def test_explain_plan_is_redacted():
    plan = [{"Plan": {"Filter": f"(email = '{EMAIL}'::text)"}}]
    engine = _FakeEngine(result=_Result([], [], scalar=plan))
    svc = DatabaseService(Settings(), engine_factory=lambda s: engine)
    result = await svc.explain_query("SELECT 1")
    assert result["ok"] is True
    assert EMAIL not in str(result)


async def test_describe_table_refuses_blocked_tables():
    import pytest

    from opsinsight.core.errors import GuardrailError
    from opsinsight.integrations.database import introspect

    for name in ("pg_shadow", "pg_catalog.pg_stat_activity"):
        with pytest.raises(GuardrailError) as exc:
            await introspect.describe_table(name, Settings())
        assert exc.value.rule == "blocked_table"
