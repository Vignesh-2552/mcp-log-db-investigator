import pytest

from opsinsight.core.errors import DatadogGuardrailError
from opsinsight.integrations.datadog.constants import MAX_QUERY_CHARS
from opsinsight.integrations.datadog.guardrail import build_field_query, validate_query


@pytest.mark.parametrize(
    "query",
    ["*", "service:checkout status:error", "delete OR drop", "@http.status_code:[400 TO 499]", "avg:cpu{*} by {host}"],
)
def test_valid_queries_pass_unchanged(query):
    assert validate_query(f"  {query} ", "hint") == query


@pytest.mark.parametrize(
    ("query", "rule"),
    [("  ", "empty_query"), ("x" * (MAX_QUERY_CHARS + 1), "query_too_long"), ("a\nb", "invalid_query"),
     ("a\x00b", "invalid_query")],
)
def test_bad_queries_are_rejected(query, rule):
    with pytest.raises(DatadogGuardrailError) as exc:
        validate_query(query, "hint")
    assert exc.value.rule == rule


@pytest.mark.parametrize("field", ["@requestId", "@http.request_id", "trace_id", "service", "@http.headers.x-request-id"])
def test_field_query_quotes_the_value(field):
    assert build_field_query(field, "R-1") == f'{field}:"R-1"'


def test_field_query_value_cannot_break_out_of_its_quotes():
    assert build_field_query("@id", 'x" OR *') == '@id:"x\\" OR *"'
    assert build_field_query("@id", 'x\\" OR *') == '@id:"x\\\\\\" OR *"'


@pytest.mark.parametrize("field", ["", "@", "bad field", "id:x OR @y", "@id\n", "*", "-service", "@-id"])
def test_bad_field_names_are_rejected(field):
    with pytest.raises(DatadogGuardrailError) as exc:
        build_field_query(field, "v")
    assert exc.value.rule == "invalid_field_name"


@pytest.mark.parametrize("value", ["", "  ", "a\nb"])
def test_bad_field_values_are_rejected(value):
    with pytest.raises(DatadogGuardrailError) as exc:
        build_field_query("@id", value)
    assert exc.value.rule == "invalid_trace_value"
