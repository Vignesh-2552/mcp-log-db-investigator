import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from opsinsight.core.config import Settings
from opsinsight.core.errors import ToolError
from opsinsight.core.limits import (
    capped_row_byte_size,
    fit_rows_to_budget,
    rows_from_result,
    truncate_row_cells,
)
from opsinsight.core.logging_config import get_logger
from opsinsight.core.redaction import enabled as redaction_enabled
from opsinsight.core.redaction import redact_row, redact_rows, redact_text
from opsinsight.core.response_cache import NULL_CACHE, ResponseCache, scope_fingerprint
from opsinsight.integrations.database import introspect
from opsinsight.integrations.database.engine import get_engine
from opsinsight.integrations.database.guardrail import (
    build_explain_sql,
    sqlalchemy_error_detail,
    validate_sql,
)
from opsinsight.service.base import BaseService
from opsinsight.service.ports import DatabaseCatalog, EngineFactory

logger = get_logger("database.service")

_FETCH_BATCH_SIZE = 50

_TRUNCATION_HINT = (
    "Select fewer columns, aggregate (COUNT/GROUP BY), or add a more selective WHERE/LIMIT "
    "to get the rest."
)


class DatabaseService(BaseService):
    """Business logic for every DB-backed tool: validate -> execute ->
    redact -> structured response. `tools/database/*.py` are thin MCP
    wrappers that just construct this service and call a method.

    The engine factory and the catalog (schema introspection) are
    constructor-injected, defaulting to the real `get_engine` and the
    `introspect` module, so tests can pass fakes instead of patching."""

    def __init__(
        self,
        settings: Settings,
        engine_factory: EngineFactory = get_engine,
        catalog: DatabaseCatalog = introspect,
        cache: ResponseCache = NULL_CACHE,
    ) -> None:
        super().__init__(settings)
        self._engine_factory = engine_factory
        self._catalog = catalog
        # Catalog metadata only (list_tables/describe_table); query results
        # are live data and are never cached.
        self._cache = cache
        self._cache_scope = scope_fingerprint("db", settings.db_dsn, settings.pii_redaction)
        # Caps DB tool calls in flight for this service instance (the
        # container keeps one per process), so a burst of calls fails fast
        # with `server_busy` instead of queueing on the connection pool.
        self._query_slots = asyncio.Semaphore(settings.db_max_concurrent_queries)

    @asynccontextmanager
    async def _query_slot(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(self._query_slots.acquire(), self.settings.db_queue_timeout_s)
        except TimeoutError:
            logger.warning(
                "DB concurrency limit (%d) reached; rejecting call after %.1fs wait",
                self.settings.db_max_concurrent_queries,
                self.settings.db_queue_timeout_s,
            )
            raise ToolError(
                rule="server_busy",
                message="Too many database queries are running right now.",
                detail="Retry in a few seconds; avoid issuing many DB queries in parallel.",
            ) from None
        try:
            yield
        finally:
            self._query_slots.release()

    def _engine(self) -> Any:
        return self._engine_factory(self.settings)

    def _cap_rows(self, rows: list[dict[str, Any]], budget: int) -> tuple[list[dict[str, Any]], bool, int]:
        """Truncates oversized cells, then keeps the rows that fit `budget` bytes."""
        cells_capped = [truncate_row_cells(row, self.settings.db_max_cell_bytes) for row in rows]
        return fit_rows_to_budget(cells_capped, budget)

    async def _fetch_within_budget(self, result: Any) -> tuple[list[str], list[dict[str, Any]], bool]:
        """Reads a server-side-cursor result (`conn.stream`) in small batches.
        Each batch is redacted, then cell-truncated, and the bytes counted are
        those that will be returned; reading stops once the response budget is
        reached, so unread rows are never pulled into memory."""
        raw_columns = list(result.keys())
        columns = rows_from_result(raw_columns, ())[0]
        rows: list[dict[str, Any]] = []
        used_bytes = 0
        budget = self.settings.db_max_response_bytes
        while True:
            batch = await result.fetchmany(_FETCH_BATCH_SIZE)
            if not batch:
                return columns, rows, False
            _, batch_rows = rows_from_result(raw_columns, batch)
            batch_rows = redact_rows(batch_rows, self.settings)
            for row in batch_rows:
                row = truncate_row_cells(row, self.settings.db_max_cell_bytes)
                used_bytes += capped_row_byte_size(row, self.settings.db_max_cell_bytes)
                rows.append(row)
                if used_bytes > budget:
                    return columns, rows, True

    def _truncation_meta(self, returned: int, fetched: int) -> dict:
        return {
            "truncated": True,
            "truncation_note": (
                f"Response capped at {self.settings.db_max_response_bytes} bytes: returned {returned} "
                f"of {fetched} fetched rows. {_TRUNCATION_HINT}"
            ),
        }

    def _sqlalchemy_error_response(self, e: SQLAlchemyError) -> dict:
        detail = sqlalchemy_error_detail(e)
        lowered = detail.lower()
        if "statement timeout" in lowered or "canceling statement" in lowered:
            logger.warning("Database query statement timeout: %s", detail)
            return ToolError(
                rule="query_timeout",
                message="Query exceeded the statement timeout.",
                detail=(
                    "Consider narrowing the time window or adding a more selective WHERE clause. "
                    "Use db_explain_query to inspect the plan before retrying."
                ),
            ).to_response()
        logger.error("Database query execution failed: %s", detail)
        return ToolError(
            rule="query_execution_error", message="Query failed to execute.", detail=detail
        ).to_response()

    async def list_tables(self, schema: str | None = None) -> dict:
        return await self._cache.acached(
            "db.list_tables", self._cache_scope, [schema], self.settings.cache_metadata_ttl_s,
            lambda: self._list_tables(schema),
        )

    async def _list_tables(self, schema: str | None) -> dict:
        try:
            async with self._query_slot():
                tables = await self._catalog.list_tables(schema, self.settings, engine=self._engine())
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)
        return self.ok({"tables": [t.to_dict() for t in tables]}, {"row_count": len(tables)})

    async def describe_table(self, table: str) -> dict:
        return await self._cache.acached(
            "db.describe_table", self._cache_scope, [table.lower()], self.settings.cache_metadata_ttl_s,
            lambda: self._describe_table(table),
        )

    async def _describe_table(self, table: str) -> dict:
        try:
            async with self._query_slot():
                detail = await self._catalog.describe_table(table, self.settings, engine=self._engine())
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)
        # Column defaults can embed literals (emails, tokens); mask before the
        # response is cached.
        for column in detail.columns:
            if column.default is not None and redaction_enabled(self.settings):
                column.default = redact_text(column.default)
        return self.ok(detail.to_dict())

    async def sample_rows(self, table: str, limit: int = 5) -> dict:
        try:
            async with self._query_slot():
                result = await self._catalog.sample_rows(table, limit, self.settings, engine=self._engine())
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)
        # Redact here even though the catalog already does: the service owns the boundary.
        result.rows = redact_rows(result.rows, self.settings)
        fetched = len(result.rows)
        result.rows, truncated, _ = self._cap_rows(result.rows, self.settings.db_max_response_bytes)
        result.row_count = len(result.rows)
        meta: dict = {"row_count": result.row_count, "truncated": truncated}
        if truncated:
            meta.update(self._truncation_meta(result.row_count, fetched))
        return self.ok(result.to_dict(), meta)

    async def explain_query(self, sql: str) -> dict:
        try:
            validated = validate_sql(sql, self.settings.db_max_rows)
            explain_sql = build_explain_sql(validated.sql)
            async with self._query_slot(), self._engine_factory(self.settings).connect() as conn:
                plan = (await conn.execute(text(explain_sql))).scalar()
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)
        return self.ok({"executed_sql": explain_sql, "plan": self._redact_plan(plan)})

    def _redact_plan(self, plan: Any) -> Any:
        """Filter constants from the SQL can appear in an EXPLAIN plan."""
        if not redaction_enabled(self.settings) or plan is None:
            return plan
        if isinstance(plan, str):
            return redact_text(plan)
        try:
            return json.loads(redact_text(json.dumps(plan, default=str)))
        except ValueError:
            return redact_text(str(plan))

    async def run_query(self, sql: str, limit: int = 200) -> dict:
        try:
            validated = validate_sql(sql, self.settings.db_max_rows, requested_limit=limit)
            async with self._query_slot():
                started = time.perf_counter()
                async with self._engine_factory(self.settings).connect() as conn:
                    result = await conn.stream(text(validated.sql))
                    columns, rows, stopped_early = await self._fetch_within_budget(result)
                elapsed_ms = (time.perf_counter() - started) * 1000
            logger.info("Executed db_run_query: %d rows returned in %.2f ms", len(rows), elapsed_ms)
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)

        fetched = len(rows)
        # Rows are already redacted and cell-truncated by _fetch_within_budget.
        rows, truncated, _ = fit_rows_to_budget(rows, self.settings.db_max_response_bytes)
        truncated = truncated or stopped_early
        meta: dict = {"row_count": len(rows), "truncated": truncated}
        if truncated:
            meta.update(self._truncation_meta(len(rows), fetched))
        return self.ok(
            {
                "rows": rows,
                "columns": columns,
                "row_count": len(rows),
                "elapsed_ms": round(elapsed_ms, 2),
                "executed_sql": validated.sql,
            },
            meta,
        )

    async def search_by_identifier(self, identifier: str, id_type: str, limit: int | None = None) -> dict:
        """`limit` caps rows per matched table (newest first where the table
        has a timestamp column); defaults to DB_MAX_ROWS."""
        try:
            async with self._query_slot():
                result = await self._catalog.search_by_identifier(
                    identifier, id_type, self.settings, limit=limit, engine=self._engine()
                )
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)
        # One byte budget shared across every matched table, in match order.
        remaining = self.settings.db_max_response_bytes
        fetched = returned = 0
        truncated = False
        for match in result.matches:
            match.rows = redact_rows(match.rows, self.settings)
            fetched += len(match.rows)
            match.rows, cut, used = self._cap_rows(match.rows, remaining)
            match.row_count = len(match.rows)
            remaining -= used
            returned += match.row_count
            truncated = truncated or cut
        meta: dict = {"row_count": returned, "truncated": truncated}
        if truncated:
            meta.update(self._truncation_meta(returned, fetched))
        return self.ok(result.to_dict(), meta)

    async def resolve_store(self, name_or_domain: str) -> dict:
        try:
            async with self._query_slot():
                result = await self._catalog.resolve_store(name_or_domain, self.settings, engine=self._engine())
        except ToolError as e:
            return e.to_response()
        except SQLAlchemyError as e:
            return self._sqlalchemy_error_response(e)
        # store_id/ambiguous were decided on every candidate; only the rows
        # shown are capped, in match order, against the response budget.
        for candidate in result.candidates:
            candidate.row = redact_row(candidate.row, self.settings)
        fetched = len(result.candidates)
        rows, truncated, _ = self._cap_rows([c.row for c in result.candidates], self.settings.db_max_response_bytes)
        result.candidates = result.candidates[: len(rows)]
        for candidate, row in zip(result.candidates, rows, strict=True):
            candidate.row = row
        meta: dict = {"candidate_count": fetched, "row_count": len(rows), "truncated": truncated}
        if truncated:
            meta.update(self._truncation_meta(len(rows), fetched))
        return self.ok(result.to_dict(), meta)
