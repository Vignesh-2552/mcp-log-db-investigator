from dataclasses import dataclass, field
from typing import Any

from opsinsight.core.models import DictableMixin


@dataclass
class EventPage:
    """One page of a logs/spans search, as returned by the client (unredacted)."""

    events: list[dict[str, Any]]
    has_more: bool = False
    status: str | None = None  # "done", or "timeout" when Datadog returned partial results
    warnings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class EventSearchResult(DictableMixin):
    executed_query: str
    window_start: str
    window_end: str
    rows: list[dict[str, Any]]
    row_count: int
    note: str | None


@dataclass
class LogFieldsResult(DictableMixin):
    query: str
    window_hours: int
    sampled_events: int
    fields: list[str]
    tag_keys: list[str]
    correlation_id_candidates: list[str]
    note: str


@dataclass
class MetricListResult(DictableMixin):
    window_hours: int
    metrics: list[str]
    note: str | None


@dataclass
class MetricsQueryResult(DictableMixin):
    executed_query: str
    window_start: str
    window_end: str
    series: list[dict[str, Any]]
    series_count: int
    note: str | None
