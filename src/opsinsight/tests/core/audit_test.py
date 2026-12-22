import json
import logging

import pytest
from fastmcp import Client

from opsinsight import prompts as _prompts  # noqa: F401  (registers prompts)
from opsinsight import resources as _resources  # noqa: F401  (registers resources)
from opsinsight import tools as _tools  # noqa: F401  (registers tools)
from opsinsight.core.app import mcp
from opsinsight.core.audit import MAX_AUDIT_ARG_CHARS, _safe_args, audit_logger

# Every tool this server exposes. A new tool must be reviewed for authorization,
# redaction and audit before being added here (docs/security-audit.md).
EXPECTED_TOOLS = {
    "db_list_tables",
    "db_describe_table",
    "db_sample_rows",
    "db_explain_query",
    "db_run_query",
    "db_search_by_identifier",
    "db_resolve_store",
    "cw_list_log_groups",
    "cw_describe_log_fields",
    "cw_run_insights_query",
    "cw_get_trace_events",
    "cw_filter_events",
    "cw_get_metric_stats",
    "nr_list_event_types",
    "nr_describe_log_fields",
    "nr_run_nrql_query",
    "dd_describe_log_fields",
    "dd_search_logs",
    "dd_search_spans",
    "dd_list_metrics",
    "dd_run_metrics_query",
    "trace_request",
    "ticket_get_issue",
    "ticket_search_issues",
    "ticket_list_comments",
}


# Every prompt this server exposes. Prompts take raw ticket text, so a new one
# must be checked for argument redaction in the audit log before being added.
EXPECTED_PROMPTS = {
    "investigate_incident",
    "trace_user_journey",
    "slow_endpoint_rca",
}


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.events.append(json.loads(record.getMessage()))


@pytest.fixture
def audit_events():
    handler = _Collector()
    previous_level = audit_logger.level
    audit_logger.addHandler(handler)
    audit_logger.setLevel(logging.INFO)
    yield handler.events
    audit_logger.removeHandler(handler)
    audit_logger.setLevel(previous_level)


async def test_registered_tools_match_the_reviewed_inventory():
    async with Client(mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names == EXPECTED_TOOLS


async def test_registered_prompts_match_the_reviewed_inventory():
    async with Client(mcp) as client:
        names = {prompt.name for prompt in await client.list_prompts()}
    assert names == EXPECTED_PROMPTS


async def test_prompt_fetch_is_audited_with_redacted_arguments(audit_events):
    ticket = "Customer victim@example.com says checkout failed"
    async with Client(mcp) as client:
        await client.get_prompt("investigate_incident", {"ticket_text": ticket})

    [event] = [e for e in audit_events if e["event"] == "prompt_get"]
    assert event["prompt"] == "investigate_incident"
    assert event["outcome"] == "ok"
    assert event["actor"] == "unauthenticated"
    assert "victim@example.com" not in json.dumps(event)
    assert "[REDACTED_EMAIL]" in event["arguments"]["ticket_text"]
    assert event["duration_ms"] >= 0


async def test_rejected_tool_call_is_audited_with_redacted_arguments(audit_events):
    sql = "DELETE FROM public.users WHERE email = 'victim@example.com'"
    async with Client(mcp) as client:
        result = await client.call_tool("db_run_query", {"sql": sql})

    assert result.structured_content["ok"] is False
    [event] = [e for e in audit_events if e["event"] == "tool_call"]
    assert event["tool"] == "db_run_query"
    assert event["outcome"] == "rejected"
    assert event["rule"] in ("blocked_operation", "root_not_select")
    assert event["actor"] == "unauthenticated"
    assert "victim@example.com" not in json.dumps(event)
    assert "[REDACTED_EMAIL]" in event["arguments"]["sql"]
    assert event["duration_ms"] >= 0


async def test_audit_arguments_are_truncated_and_cannot_inject_lines(audit_events):
    sql = "SELECT 1 -- " + "x" * (MAX_AUDIT_ARG_CHARS + 500) + '\n{"event": "forged"}'
    async with Client(mcp) as client:
        await client.call_tool("db_explain_query", {"sql": "INSERT INTO t VALUES (1); " + sql})

    [event] = [e for e in audit_events if e["event"] == "tool_call"]
    assert "truncated" in event["arguments"]["sql"]
    assert len(event["arguments"]["sql"]) < MAX_AUDIT_ARG_CHARS + 100
    assert not any(e.get("event") == "forged" for e in audit_events)


async def test_every_registered_tool_has_read_only_hint():
    async with Client(mcp) as client:
        tools = await client.list_tools()
    missing = [t.name for t in tools if not (t.annotations and t.annotations.read_only_hint is True)]
    assert missing == []


async def test_tool_schema_pins_parameter_bounds():
    async with Client(mcp) as client:
        by_name = {t.name: t.input_schema["properties"] for t in await client.list_tools()}

    assert by_name["db_run_query"]["limit"]["minimum"] == 1
    assert by_name["db_run_query"]["limit"]["maximum"] == 500
    assert by_name["db_run_query"]["sql"]["maxLength"] == 50_000
    assert by_name["cw_filter_events"]["minutes"]["minimum"] == 1
    assert by_name["cw_filter_events"]["minutes"]["maximum"] == 10_080
    assert by_name["cw_run_insights_query"]["query"]["maxLength"] == 10_000
    assert by_name["nr_run_nrql_query"]["query"]["maxLength"] == 20_000
    assert by_name["nr_list_event_types"]["hours"]["minimum"] == 1
    assert by_name["nr_list_event_types"]["hours"]["maximum"] == 168
    assert by_name["dd_search_logs"]["query"]["maxLength"] == 10_000
    assert by_name["dd_search_logs"]["limit"]["maximum"] == 1000
    assert by_name["dd_list_metrics"]["hours"]["maximum"] == 168
    assert by_name["ticket_search_issues"]["limit"]["minimum"] == 1
    assert by_name["ticket_search_issues"]["limit"]["maximum"] == 100


def test_integer_card_numbers_in_arguments_are_masked_but_epochs_are_kept():
    safe = _safe_args({"ids": [4111111111111111, 1786538460000], "card": 4111111111111111, "limit": 10})

    assert safe == {"ids": ["[REDACTED_CARD]", 1786538460000], "card": "[REDACTED_CARD]", "limit": 10}


def test_nested_arguments_are_redacted():
    safe = _safe_args({"dimensions": {"user": "a@b.com", "api_key": "k"}, "log_groups": ["a@b.com"]})

    assert safe == {
        "dimensions": {"user": "[REDACTED_EMAIL]", "api_key": "[REDACTED]"},
        "log_groups": ["[REDACTED_EMAIL]"],
    }
