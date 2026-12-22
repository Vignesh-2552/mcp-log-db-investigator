# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A [FastMCP](https://gofastmcp.com) server exposing safe, **read-only** tools for investigating
support tickets: schema discovery + query execution against Postgres, log/metric access
against AWS CloudWatch, log/event access against New Relic (NRQL), and log/span/metric access
against Datadog. It's meant to be
driven by a client model (Claude Desktop, Cursor) that writes queries in natural-language
conversation — the server's job is to supply enough grounding context (schema, field
discovery, a query cookbook) that the model generates correct queries, and to validate +
execute them safely. See `docs/design.md` for the as-built design (§3.1 explains why
query generation is client-side, not server-side; §4.5 lists items from the original draft
that are still not implemented).

Cross-source tracing of one identifier is `trace_request` (`service/trace_service.py`,
`TraceService`): it loops over registered `TraceSource` adapters (`service/trace_sources.py`,
one per source, each wrapping that source's *service*, never its client), runs them in
parallel with a per-source timeout, and merges hits into one timeline; one source failing is
reported in `data.sources` rather than failing the call. `TraceService` has no source-specific
code: adding a source to `trace_request` means writing one adapter and registering it in
`default_trace_sources()`. Anything broader is still merged by
the client model. `investigation_start` is **not implemented**; don't assume it exists.

**Ticket tools** (`ticket_get_issue`, `ticket_search_issues`, `ticket_list_comments`) read Linear
and Jira Cloud through `TicketService` (`service/ticket_service.py`). It depends on one
`TicketProvider` Protocol (`service/ports.py`) implemented by `LinearClient` and `JiraClient` in
`integrations/tickets/` (one source package, two providers, so the service imports only its own
integrations). Providers are injected as factories keyed by name (`providers={"linear": ...}`).
`TICKET_PROVIDER=auto` picks the one configured provider; with both, calls must pass `provider`
(ids look the same). Ticket responses are **never cached**, set
`meta.content_trust: "untrusted_user_content"`, carry people without email, and are redacted
with `redact_row` (not `redact_text`, which ignores `PII_REDACTION`) before truncation. Jira's
ADF bodies go through `integrations/tickets/adf.py`. The ticket status change in
`docs/plan/ticket-systems-linear-jira.md` is **not implemented**; the server is still read-only.

**MCP prompts** live in `prompts/` (one file per prompt: `investigate_incident`,
`trace_user_journey`, `slow_endpoint_rca`), registered with `@mcp.prompt()` and imported by
`server.py` like tools and resources. They are pure string formatting (no I/O, no settings, no
clock): each returns workflow instructions built from `prompts/common.py`'s shared
`INVESTIGATION_RULES`, with user input wrapped by `quote_input` so ticket text reads as data.
A prompt's time window is passed through as text; the client model converts it to ISO start/end.
`prompts/common_test.py` fails if a prompt names a tool that isn't registered, and
`core/audit_test.py` pins `EXPECTED_PROMPTS`. `AuditMiddleware.on_get_prompt` audits each fetch
with redacted arguments.

## Commands

```powershell
uv sync                                          # install deps
copy .env.example .env                           # then fill in DB_URL, AWS_*, NEW_RELIC_*
uv run pytest -m "not integration"            # unit tests, no external deps
uv run pytest src/opsinsight/integrations/database/guardrail_test.py -q  # one test file
uv run pytest -k test_limit_clamped              # one test by name
uv run pytest -m integration                     # requires a reachable Postgres; auto-skips otherwise
                                                 # (reachability timeout: PG_CHECK_TIMEOUT_S, default 10)
uv run ruff check .                              # lint
uv run investigation-server                      # start the MCP server (streamable HTTP, :8001/mcp by default)
```

**Tests live beside the code they test**: `foo.py` → `foo_test.py` in the same folder
(`pytest` collects `*_test.py` under `src/`; there is no `tests/` folder). A module may have
more than one test file, named `<module>_<topic>_test.py` (e.g.
`service/database_service_limits_test.py`); tests needing a real Postgres are
`*_integration_test.py` and marked `integration`. Test files and `conftest.py` are excluded
from the wheel, the Docker image and coverage.

`asyncio_mode = "auto"` is set in `pyproject.toml` — async test functions run without needing
`@pytest.mark.asyncio`.

## Architecture

All code lives in the `opsinsight` package under `src/opsinsight/` (imports are `from opsinsight.<module> ...`).
Paths below without a `src/` prefix are relative to that package directory.

**Layering is strict and one-directional**: `tools/*` (thin `@mcp.tool()`-decorated wrappers)
→ `service/*` (business logic, one class per source) → `integrations/<source>/guardrail.py`
(validate/reject, pure functions, no I/O) → `integrations/<source>/client.py` or `engine.py`
(actual network/DB I/O). Guardrail functions never touch the network; service methods never
build a query without passing it through the guardrail first.

**`src/opsinsight/service/` holds one class per source** — `DatabaseService`,
`CloudWatchLogsService`, `CloudWatchMetricsService`, `NewRelicService`, `DatadogService`, `TicketService`
(`service/database_service.py`, `service/cloudwatch_logs_service.py`,
`service/cloudwatch_metrics_service.py`, `service/newrelic_service.py`, `service/datadog_service.py`), all inheriting `BaseService` (`service/base.py`) for the
shared `Settings` handle and the `ok(data, meta)` success-envelope helper. This is where a
tool's actual logic (validate → execute → redact → structured response) lives; error-response
translation for that source's exception family (`SQLAlchemyError` /
`BotoCoreError`+`ClientError` / `httpx.HTTPError`) is a private method on the same class
(`_sqlalchemy_error_response`, `_aws_error_response` — shared by both CloudWatch services via
`service/cloudwatch_common.py` — `_httpx_error_response`) rather than a
shared abstract method, since the three sources don't share an exception type — forcing one
would violate interface segregation for no benefit. Cross-tool logic that one source's several
tools share (e.g. CloudWatch's `run_insights_query`, used by both `cw_run_insights_query` and
`cw_get_trace_events`) is just another method on that source's service class, called from the
other public methods — composition over duplicating the polling/cost-ceiling logic per tool.
Network/DB clients are **constructor-injected** on every service — `DatabaseService`
(`engine_factory`, `catalog`; defaults `get_engine` and the `introspect` module),
`CloudWatchLogsService` (`logs_client_factory`), `CloudWatchMetricsService`
(`metrics_client_factory`) and `NewRelicService` (`run_nrql_fn`) — dependency inversion, so
unit tests pass a fake into the constructor instead of monkeypatching module state. The
injected types are Protocols in `service/ports.py` (`LogsClient`, `MetricsClient`,
`NrqlRunner`, `EngineFactory`, `DatabaseCatalog`) listing only the methods services call.

**Source-agnostic helpers live in `core/`**, not in one source's package: `core/time_window.py`
(`clamp_window`, `parse_iso8601`; takes an `error_cls` so CloudWatch still raises
`CWGuardrailError`) and `core/limits.py` (`truncate_cell`, `truncate_row_cells`,
`fit_rows_to_budget`). A service must not import another source's `integrations/*` module.

**`tools/*` are thin MCP wrappers, nothing else**: each source is its own package
(`tools/database/`, `tools/cloudwatch/`, `tools/newrelic/`) with **one file per tool**, named
after the tool itself (e.g. `tools/database/db_resolve_store.py`). A tool file's only job is
the `@mcp.tool()` decorator, the docstring the client model reads, and the parameter schema —
the body is one line pulling that source's service off the container and calling the matching
method (see `tools/newrelic/nr_list_event_types.py` for the smallest complete example). Do not
put logic in a tool file; if you're tempted to, it belongs on the service class instead. The
one deliberate exception is inventory tools (`db_list_tables`, `cw_list_log_groups`,
`nr_list_event_types`): their service methods send a hardcoded, parameter-free (or
window-clamped) query straight to the client, bypassing the query guardrail, since there's no
user-supplied query text to validate — `nr_list_event_types` in particular sends `SHOW EVENT
TYPES`, which isn't a `SELECT` and would otherwise be rejected by `validate_nrql`.

**`core/container.py` is the composition root** — the one place that constructs services and
wires their dependencies. `Container` lazily builds and caches (singleton-scoped, per
container instance) `database_service`/`cloudwatch_logs_service`/`cloudwatch_metrics_service`/
`newrelic_service`/`trace_service`/`ticket_service`, each backed by
`self.settings` (which resolves through `get_settings()` unless a `Settings` override was
passed to the constructor). Every dependency — `settings`, or a fully pre-built service — can
also be injected via `Container(...)` keyword arguments; tests that want an isolated object
graph build their own `Container` rather than reaching for the process-wide one.
`get_container()` returns the process-wide singleton that `tools/*` call
(`get_container().database_service.list_tables(...)`); `reset_container()` drops it so the
next `get_container()` rebuilds against current `Settings` — call it after
`get_settings.cache_clear()` in any test that routes through the container, the same way
`reset_engine()` is called for the DB engine (`src/opsinsight/conftest.py`'s `settings_override` does
both). This container is *not* the seam individual service unit tests use — those construct
the service directly with an injected fake client (see below) since that's simpler when you
only need one service; the container exists for wiring the full tools → services graph in
`server.py` and for tests that want that whole graph pre-assembled.

**Three independent data sources, one shared pattern**: `database` (SQLAlchemy/asyncpg +
`sqlglot` AST validation), `cloudwatch` (boto3 Logs Insights + a log-group allowlist + a
bytes-scanned cost ceiling), `newrelic` (NerdGraph GraphQL + a regex-based NRQL guardrail,
since NRQL has no AST parser like sqlglot). Each source has a `*_list_*` inventory tool
(`db_list_tables`, `cw_list_log_groups`, `nr_list_event_types`) and a `*_describe_*`
grounding tool (`db_describe_table`, `cw_describe_log_fields`, `nr_describe_log_fields`, which
uses NRQL's `keyset()` and separately flags likely trace/correlation-id attributes) that
should be called before writing a query against unfamiliar fields. Skipping the
grounding step is the main cause of queries that silently return zero rows because a field
name was guessed wrong.

**`core/app.py` holds the single shared `mcp = FastMCP(...)` instance in its own module**,
imported by every tool/resource/prompt module as `from opsinsight.core.app import mcp`. This exists
specifically so `server.py` (which is also the entry point run via `-m`/`investigation-server`)
never gets circularly imported — see the comment in `core/app.py` if touching this.

**Registration is import-side-effect based**: `src/opsinsight/tools/__init__.py` imports the six
tool packages (`cloudwatch`, `database`, `datadog`, `newrelic`, `tickets`, `trace`); each package's own `__init__.py` in
turn imports every tool file in it purely for the `@mcp.tool()` decorator to run, and
re-exports the tool function so it can also be imported as `from opsinsight.tools.<source> import
<tool_name>`. `src/opsinsight/resources/__init__.py` does the same for `@mcp.resource()`. `server.py`
imports both top-level `__init__` modules before calling `mcp.run()`. A new tool file must be
added to its source package's `__init__.py` import list (and, transitively, the source
package must already be listed in `src/opsinsight/tools/__init__.py`) or it will never register.

**Errors are structured and self-correcting by design**: every guardrail raises a `ToolError`
subclass (`GuardrailError`, `CWGuardrailError`, `NewRelicGuardrailError`, `TicketGuardrailError` in `core/errors.py`)
carrying a machine-readable `rule` plus a `detail` string explaining what to change — never a
bare "denied". The service method behind each tool (not the one-line tool file) catches
`ToolError`s and converts them via `.to_response()` into `{"ok": False, "error": {...}}`;
successful results always follow `{"ok": True, "data": {...}, "meta": {...}}` (built with
`BaseService.ok`). Preserve this shape in any new tool.

**Settings are one `pydantic-settings` object** (`core/config.py`), loaded once via
`@lru_cache def get_settings()`. Tests that change env vars must call
`get_settings.cache_clear()` (and, for DB tests, `await reset_engine()` from
`integrations/database/engine.py`; for real boto3 clients, `reset_clients()` from
`integrations/cloudwatch/client.py`) — see `src/opsinsight/conftest.py`'s `settings_override` fixture
and `src/opsinsight/service/newrelic_service_test.py` for the pattern. Unit tests construct the service
class directly (`CloudWatchLogsService(get_settings(), logs_client_factory=lambda s: fake_client)`,
`NewRelicService(get_settings(), run_nrql_fn=fake_run_nrql)`) rather than monkeypatching —
prefer that constructor-injection seam over `monkeypatch.setattr` when a new service method
needs a fake client/network call in tests.

**Redaction is centralized and applied at the tool boundary**, not deeper in the stack:
`core/redaction.py` masks PII by column name (`PII_COLUMN_NAMES`) and by regex pattern
(email/card/Aadhaar/PAN/phone) applied to both DB row values and raw log message text.
Every tool that returns rows/log content calls `redact_rows`/`redact_log_event` right before
building its response — do the same in new tools rather than relying on upstream masking.
Because masking keys on the *output* column name, `validate_sql` rejects a sensitive column
that would come back under another name (`password_hash AS x`, `upper(token)`, UNION branches,
column-alias lists, nested queries, table functions and `VALUES`: `sensitive_column_renamed`) and whole-row values (`row_to_json(u)`:
`whole_row_reference`). Error `detail` strings are redacted too (`sqlalchemy_error_detail`,
`aws_error_response`, the NR error paths), since Postgres echoes offending values. Card numbers
are Luhn-checked so long numeric ids aren't masked. DB cells go through `core/limits.py`'s
`rows_from_result` (JSON-safe values, `bytea` as text or `\x` hex, duplicate column names
suffixed `_2`) *before* redaction.

**The query cookbook (`src/opsinsight/data/query_cookbook.yaml`, exposed as the `docs://query-cookbook`
resource) is a deliberate accuracy lever**, not just documentation — per design doc §4.4,
giving the client model curated example queries measurably improves generation accuracy over
schema alone. When a query pattern proves useful or a source's field-naming quirk causes
repeated bad queries, add/update a cookbook entry rather than only fixing it in prose.

**CloudWatch cost/window safety**: `cw_run_insights_query` enforces a time-window cap
(`clamp_window`), polls with exponential backoff (`poll_query_with_backoff`), and aborts +
reports as soon as `bytesScanned` exceeds `CW_MAX_BYTES_SCANNED` (checked on every poll, not
just at the end) — bytes scanned is always logged and returned in `meta`, since Logs Insights
bills per GB scanned. A query still running when `CW_POLL_MAX_WAIT_S` runs out is **stopped**
and reported as `status: "Stopped"`: no tool accepts a `query_id`, so a query left running would
keep scanning with no ceiling. `filter_log_events` calls follow `nextToken` (up to
`FILTER_EVENTS_MAX_PAGES`), since AWS returns empty pages mid-scan. CloudWatch and NRQL rows are
capped at `CW_MAX_RESPONSE_BYTES` / `NR_MAX_RESPONSE_BYTES` (`meta.truncated`).

**Response cache** (`core/response_cache.py`, `CACHE_BACKEND=memory|redis|none`): one
`ResponseCache` built in `Container.response_cache` and constructor-injected (`cache=`) into
`DatabaseService`, `CloudWatchLogsService` and `NewRelicService` (default `NULL_CACHE`, so unit
tests are uncached unless they pass one). Public methods wrap a private `_method` with
`cache.cached(...)` (sync, CloudWatch) or `cache.acached(...)` (async). Only successful,
already-redacted responses for stable data are stored: catalog/inventory metadata
(`CACHE_METADATA_TTL_S`) and CloudWatch Insights results whose window closed at least
`CW_RESULT_CACHE_SETTLE_S` ago and finished `Complete` (`CW_RESULT_CACHE_TTL_S`). Never cache
`run_query`, NRQL, or an open window. Each service's `_cache_scope` (`scope_fingerprint`) must
include everything that changes the response (DSN/account/region, allowlist, response budget,
`pii_redaction`). The cache fails open: backend errors become misses and the backend is skipped
for `CACHE_RETRY_AFTER_S`. The Redis backend (`integrations/redis/client.py`, optional
`[redis]` extra) is the only cache I/O; `doctor`'s `check_cache` PINGs it.

**Engines and clients are cached per configuration, not globally**: `get_engine(settings)` keys
on DSN + session timeouts and `get_logs_client`/`get_metrics_client` key on region + credentials,
so a service built with an override `Settings` really talks to that DB/account. `introspect.*`
takes `settings` and passes the engine into its TTL-cached catalog helpers, so cached catalog
results are per-database too.

**NRQL guardrail masks literals first**: `validate_nrql`/`enforce_nrql_window` run their regexes
over the query with string literals and comments blanked out (same length, so offsets map back),
so `WHERE message LIKE '%update;%'` isn't rejected. `nr_run_nrql_query` also caps the
`SINCE`/`UNTIL` span at `NR_MAX_WINDOW_HOURS` and injects `SINCE NR_DEFAULT_WINDOW_HOURS hours
ago` when absent; unparseable `SINCE` forms are rejected (`unsupported_time_range`). Both are
parenthesis-depth aware (`_enclosing_groups`; a repeated `SINCE`/`UNTIL` in one (sub)query is
rejected as `duplicate_time_clause`): every `LIMIT` is clamped (a subquery's
`LIMIT MAX` included), every (sub)query's `SINCE`/`UNTIL` span is capped, and the default
`SINCE`/outer `LIMIT` go on the top-level query, never into a subquery.

**Datadog** (`DatadogService`, `integrations/datadog/`, `dd_*` tools) reads logs, APM spans and
metrics through `DatadogClient`, injected as `client_factory`. There is no keyword blocklist on
purpose: the client only calls fixed read endpoints. `DD_SITE` must be in `DATADOG_SITES`
(`core/config.py`), because both keys are sent to that host; the client checks it, not `Settings`,
so a bad value only breaks the `dd_*` tools. `/api/v1/query` reports query errors
in an HTTP 200 body, so the client checks `status`/`error`. Redact events while their attributes
are still nested (masking is by key) through `_redact_event`, which also masks `key:value` tags and
flat dotted keys and keeps `SPAN_ID_FIELDS` out of the card-number mask.
`meta.partial` / `meta.truncated` must survive any refactor: they are how the model learns a
search was incomplete. Only `dd_describe_log_fields` and `dd_list_metrics` are cached.

**HTTP transport security** lives in `core/transport_security.py` and is applied only in
`server.run()` for the HTTP transport: `MCP_AUTH_TOKEN` bearer auth (fail closed on a non-loopback
`SERVER_HOST` without it) and always-strict Host/Origin checks. **Audit**: `core/audit.py`'s
`AuditMiddleware` (registered on the shared `mcp` in `core/app.py`) logs one JSON event per tool
call/prompt fetch/resource read. `src/opsinsight/core/audit_test.py` pins the registered tool inventory — adding a tool
means updating that set after reviewing it for authorization, redaction and audit.

**DB safety is defense-in-depth**: `sqlglot`-based AST validation (single `SELECT`/`WITH...SELECT`/
`UNION`/`INTERSECT`/`EXCEPT` only, blocked node types incl. `SELECT INTO`/`FOR UPDATE`, a dangerous-function denylist matched by exact
name *and* prefix — `dblink*`, `pg_sleep*`, advisory locks, `lo_*`, `query_to_xml` and friends —
LIMIT injection/clamping) in
`integrations/database/guardrail.py`, *plus* session-level hardening in
`integrations/database/engine.py` (`default_transaction_read_only = on`, statement timeout,
idle-in-transaction timeout), sent as asyncpg `server_settings` in the connection startup
packet. Don't move these to a `SET` in a pool "connect" listener: SQLAlchemy's asyncpg adapter
runs it inside an implicit transaction that is rolled back after the first checkout, silently
dropping the timeout (`test_session_hardening_survives_pooled_checkouts` catches this). The
guardrail also blocks credential/session catalogs (`BLOCKED_TABLES`: `pg_shadow`,
`pg_stat_activity`, ...) — the DB role itself is meant to be the last line of defense, not the
application layer alone.

**Load limits**:
- **Rate limit:** `core/rate_limit.py` builds a global FastMCP `RateLimitingMiddleware` (`RATE_LIMIT_RPS`/`RATE_LIMIT_BURST`). It is added in `server.run()`, after `AuditMiddleware`, so rejected requests are still audited.
- **Concurrency slots:** in `DatabaseService`, every DB method runs inside `self._query_slot()`, a semaphore of `DB_MAX_CONCURRENT_QUERIES` that fails with `server_busy` after `DB_QUEUE_TIMEOUT_S`. New DB methods must use it too.
- **Response budget:** row-returning methods pass rows through `_cap_rows` (cell truncation plus `fit_rows_to_budget` against `DB_MAX_RESPONSE_BYTES`) and report `meta.truncated`. Redact before capping, so a truncated cell can't hide part of a secret from the redaction regexes.
- **Search fan-out:** `introspect`'s search fan-outs use `_gather_bounded` (`SEARCH_FANOUT_CONCURRENCY`) rather than an unbounded `asyncio.gather`.
