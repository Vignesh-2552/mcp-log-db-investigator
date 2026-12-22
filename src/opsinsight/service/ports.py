"""The interfaces services depend on (dependency inversion).

Services type their injected clients against these Protocols instead of the
concrete boto3 / httpx / SQLAlchemy objects, so a fake that implements the
same methods can be passed in tests. Only the methods services actually call
are listed (interface segregation).
"""

from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from opsinsight.core.config import Settings
from opsinsight.integrations.database.models import (
    IdentifierSearchResult,
    SampleRowsResult,
    StoreResolutionResult,
    TableDescription,
    TableSummary,
)
from opsinsight.integrations.datadog.models import EventPage
from opsinsight.integrations.tickets.models import CommentPage, Ticket, TicketSearchHit


class Paginator(Protocol):
    def paginate(self, **kwargs: Any) -> Iterable[dict[str, Any]]: ...


class LogsClient(Protocol):
    """The subset of boto3's CloudWatch Logs client the services use."""

    def get_paginator(self, operation_name: str) -> Paginator: ...
    def filter_log_events(self, **kwargs: Any) -> dict[str, Any]: ...
    def start_query(self, **kwargs: Any) -> dict[str, Any]: ...
    def get_query_results(self, *, queryId: str) -> dict[str, Any]: ...
    def stop_query(self, *, queryId: str) -> dict[str, Any]: ...


class MetricsClient(Protocol):
    """The subset of boto3's CloudWatch client the services use."""

    def get_metric_statistics(self, **kwargs: Any) -> dict[str, Any]: ...


LogsClientFactory = Callable[[Settings], LogsClient]
MetricsClientFactory = Callable[[Settings], MetricsClient]

# Runs one NRQL query; returns {"results": [...], "metadata": {...}}.
NrqlRunner = Callable[[str, Settings], Awaitable[dict[str, Any]]]


class DatadogApi(Protocol):
    """The Datadog reads `DatadogService` needs. Implemented by
    `integrations/datadog/client.py::DatadogClient`."""

    async def search_logs(self, query: str, start: datetime, end: datetime, limit: int, sort: str) -> EventPage: ...
    async def search_spans(self, query: str, start: datetime, end: datetime, limit: int, sort: str) -> EventPage: ...
    async def query_metrics(self, query: str, start: datetime, end: datetime) -> list[dict[str, Any]]: ...
    async def list_active_metrics(self, since: datetime) -> list[str]: ...


DatadogClientFactory = Callable[[Settings], DatadogApi]

EngineFactory = Callable[[Settings], AsyncEngine]


class DatabaseCatalog(Protocol):
    """Catalog lookups `DatabaseService` needs. The default implementation is
    the `integrations.database.introspect` module."""

    async def list_tables(self, schema: str | None, settings: Settings | None = None) -> list[TableSummary]: ...
    async def describe_table(self, table: str, settings: Settings | None = None) -> TableDescription: ...
    async def sample_rows(self, table: str, limit: int, settings: Settings | None = None) -> SampleRowsResult: ...
    async def search_by_identifier(
        self, identifier: str, id_type: str, settings: Settings | None = None, limit: int | None = None
    ) -> IdentifierSearchResult: ...
    async def resolve_store(
        self, name_or_domain: str, settings: Settings | None = None
    ) -> StoreResolutionResult: ...


class TicketProvider(Protocol):
    """One ticket system (Linear, Jira). Implemented by
    `integrations/tickets/linear_client.py::LinearClient` and
    `jira_client.py::JiraClient`; `TicketService` never branches on which."""

    name: str

    async def get_issue(self, ticket_id: str) -> Ticket: ...
    async def search_issues(self, text: str | None, jql: str | None, limit: int) -> list[TicketSearchHit]: ...
    async def list_comments(self, ticket_id: str, limit: int) -> CommentPage: ...


TicketProviderFactory = Callable[[Settings], TicketProvider]
