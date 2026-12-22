# System Design: Log & Database Investigation MCP Server

**Version:** 0.2
**Status:** As-built (updated from the 0.1 draft to match the current codebase)
**Date:** 17 August 2026

Per-tool inputs, outputs, and examples live in [`docs/tool-reference.md`](tool-reference.md). This document is the architecture and safety model, not a changelog.

---

## 1. Problem Statement

When a client raises a support ticket ("payments failed for 20 minutes yesterday", "this user's order is stuck"), an engineer currently has to:

1. Open the AWS Console, find the right log group, hand-write a CloudWatch Logs Insights query.
2. Open a DB client, hand-write SQL against the read replica to check the record state.
3. Optionally query New Relic (NRQL) for the same window.
4. Manually correlate the sources by `request_id` / `order_id` / timestamp.
5. Repeat 5–10 times as the hypothesis changes.

This is slow, requires tribal knowledge of the schema and log formats, and is only doable by the few engineers who have production access.

## 2. Goal

Build an **MCP (Model Context Protocol) server** using **FastMCP** that exposes safe, **read-only** tools for:

- **Database access** — schema discovery + query execution against Postgres.
- **CloudWatch access** — log group discovery + Logs Insights / FilterLogEvents / metrics.
- **New Relic access** — event-type discovery + NRQL execution via NerdGraph.
- **Datadog access** — log and APM span search, field discovery, metric listing and queries.

The server is connected to **Cursor** and/or **Claude Desktop**, so the engineer can investigate a ticket in natural language, and the model drives the tools to gather evidence and produce a root-cause summary.

### 2.1 Non-Goals (current)

| Out of scope | Reason |
|---|---|
| Any write/DDL/DML to the database | Read-only by design; safety boundary |
| Automatic remediation (restart, redeploy, rollback) | Requires a human approval loop |
| Direct production DB (primary) access | Replica / read-only role only, to protect prod traffic |
| Multi-tenant / customer-facing access | Internal engineering tool only |
| Log ingestion or retention management | Owned by the platform team |
| Server-side cross-source correlation | Client model fans out to each source and merges results (see §4.5) |
| Composite investigation tools (`investigation_start`) | Not implemented; see §4.5. MCP prompts give guided workflows instead (§4.6) |

## 3. High-Level Architecture

```
┌──────────────────────────┐
│  Cursor  /  Claude App   │   ← engineer types: "why did order 88213 fail?"
│      (MCP Client)        │
└───────────┬──────────────┘
            │  MCP protocol (stdio via uvx, or streamable HTTP :8001/mcp)
┌───────────▼──────────────────────────────────────────────────────────┐
│              FastMCP Investigation Server                            │
│                                                                      │
│  ┌────────────┐  ┌──────────────┐  ┌──────────────────────────────┐  │
│  │  Tools     │  │  Resources   │  │  Prompts (prompts/)          │  │
│  │  (thin     │  │  schema://   │  │  investigate_incident        │  │
│  │   wrappers)│  │  logs://     │  │  trace_user_journey          │  │
│  │            │  │  docs://     │  │  slow_endpoint_rca           │  │
│  └─────┬──────┘  └──────┬───────┘  └──────────────────────────────┘  │
│        │                │                                            │
│  ┌─────▼────────────────▼────────────────────────────────────────┐   │
│  │  Container (composition root)                                 │   │
│  │  Database / CloudWatchLogs+Metrics / NewRelic / Trace services│   │
│  └─────┬─────────────────────┬─────────────────────┬─────────────┘   │
│        │                     │                     │                 │
│  ┌─────▼────────┐     ┌──────▼─────────┐    ┌──────▼──────────┐      │
│  │ DB guardrail │     │ CW guardrail   │    │ NRQL guardrail  │      │
│  │ (sqlglot)    │     │ (allowlist,    │    │ (regex SELECT,  │      │
│  │              │     │  window, bytes)│    │  LIMIT clamp)   │      │
│  └─────┬────────┘     └──────┬─────────┘    └──────┬──────────┘      │
│        │                     │                     │                 │
│  ┌─────▼────────┐     ┌──────▼─────────┐    ┌──────▼──────────┐      │
│  │ SQLAlchemy   │     │ boto3          │    │ httpx NerdGraph │      │
│  │ + asyncpg    │     │ logs/metrics   │    │                 │      │
│  └─────┬────────┘     └──────┬─────────┘    └──────┬──────────┘      │
│        │                     │                     │                 │
│  stderr operational logs (guardrail decisions, errors, bytes scanned)│
└────────┬─────────────────────┼─────────────────────┼─────────────────┘
         │                     │                     │
┌────────▼─────────┐  ┌────────▼──────────────┐  ┌───▼────────────────┐
│ Postgres         │  │ AWS CloudWatch Logs   │  │ New Relic NerdGraph│
│ (read-only role, │  │ + CloudWatch Metrics  │  │ (NRQL)             │
│  session harden) │  │ (read-only IAM)       │  │                    │
└──────────────────┘  └───────────────────────┘  └────────────────────┘
```

### 3.1 Key Design Decision: Who Generates the Query?

There are two options:

| Option | How it works | Verdict |
|---|---|---|
| **A. Server-side generation** | A `generate_sql(question)` tool calls an LLM inside the server to produce SQL. | ❌ Duplicate LLM cost, extra latency, server needs its own API key, loses conversation context. |
| **B. Client-side generation + server-side validation** ✅ | The server exposes **schema** and **log-field metadata** as resources/tools. The client model (Claude/Cursor) writes the query. The server **validates and executes** it. | ✅ Adopted. The model already has the ticket context; the server stays a thin, safety-focused execution layer. |

**We adopt Option B.** "Query generation" in this system means: *the server supplies enough structured context that the client model can reliably generate a correct query, and rejects anything unsafe.*

Skipping the grounding step (`db_describe_table`, `cw_describe_log_fields`, `nr_describe_log_fields`) is the main cause of queries that silently return zero rows because a field name was guessed wrong.

### 3.2 Internal Layering

Layering is strict and one-directional:

```
tools/*  →  service/*  →  integrations/<source>/guardrail.py  →  integrations/<source>/client.py | engine.py
```

| Layer | Role | Rule |
|---|---|---|
| `src/opsinsight/tools/<source>/` | Thin `@mcp.tool()` wrappers | One file per tool, named after the tool. Docstring + parameter schema + one call into the source's service. No business logic. |
| `src/opsinsight/service/` | Business logic | One class per source (`DatabaseService`, `CloudWatchLogsService`, `CloudWatchMetricsService`, `NewRelicService`), plus `TraceService`, all inheriting `BaseService` for `Settings` and the `ok(data, meta)` envelope. Validate → execute → redact → structured response. |
| `src/opsinsight/integrations/<source>/guardrail.py` | Validate / reject | Pure functions, no I/O. Service methods never execute a user-supplied query without passing it through the guardrail first. |
| `src/opsinsight/integrations/<source>/client.py` or `engine.py` | Network / DB I/O | SQLAlchemy+asyncpg, boto3, httpx NerdGraph. |

**Inventory tools are the one deliberate exception to "every query goes through the guardrail":** `db_list_tables`, `cw_list_log_groups`, and `nr_list_event_types` send a hardcoded, parameter-free (or window-clamped) query straight to the client, because there is no user-supplied query text to validate. `nr_list_event_types` in particular sends `SHOW EVENT TYPES`, which isn't a `SELECT` and would otherwise be rejected by `validate_nrql`.

Cross-tool logic that one source's several tools share (e.g. CloudWatch's `run_insights_query`, used by both `cw_run_insights_query` and `cw_get_trace_events`) is another method on that source's service class — composition over duplicating polling/cost-ceiling logic.

Network/DB clients are **constructor-injected** on every service: `DatabaseService` (`engine_factory`, `catalog`), `CloudWatchLogsService` (`logs_client_factory`), `CloudWatchMetricsService` (`metrics_client_factory`) and `NewRelicService` (`run_nrql_fn`), typed by the Protocols in `service/ports.py`. Unit tests pass a fake into the constructor instead of monkeypatching module state. Source-agnostic helpers (`clamp_window`, `fit_rows_to_budget`) live in `core/time_window.py` and `core/limits.py`.

### 3.3 Composition Root and Registration

`src/opsinsight/core/container.py` is the composition root — the one place that constructs services and wires their dependencies. `Container` lazily builds and caches (singleton-scoped, per container instance) `database_service` / `cloudwatch_logs_service` / `cloudwatch_metrics_service` / `newrelic_service` / `trace_service`. Tools call `get_container().database_service.list_tables(...)`. Tests that want an isolated object graph construct their own `Container`; `reset_container()` drops the process-wide singleton so the next `get_container()` rebuilds against current `Settings`.

`src/opsinsight/core/app.py` holds the single shared `mcp = FastMCP("investigation-server")` instance. It lives in its own module so `server.py` (the entry point run via `investigation-server` / `-m`) never gets circularly imported.

Registration is import-side-effect based: `src/opsinsight/tools/__init__.py` imports the three source packages; each package's `__init__.py` imports every tool file so the `@mcp.tool()` decorator runs. `src/opsinsight/resources/__init__.py` does the same for `@mcp.resource()`. `server.py` imports both top-level packages before `mcp.run()`. A new tool file must be added to its source package's `__init__.py` or it will never register.

Settings are one `pydantic-settings` object (`src/opsinsight/core/config.py`), loaded once via `@lru_cache def get_settings()`. Tests that change env vars must call `get_settings.cache_clear()` (and, for DB tests, `await reset_engine()`).

## 4. Tool Catalog

All tools return structured JSON. All are read-only. Success is always `{"ok": True, "data": {...}, "meta": {...}}`; failures are `{"ok": False, "error": {rule, message, detail, allowed}}`.

### 4.1 Database Tools

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `db_list_tables` | `schema?: str` | table names + row estimates + comments | Cached ~10 min. Hardcoded catalog query; no user SQL. |
| `db_describe_table` | `table: str` | columns, types, nullability, PK/FK, indexes | The main grounding tool for query generation |
| `db_sample_rows` | `table: str`, `limit: int = 5` | sample rows, PII-masked | Helps the model learn value formats (e.g. status enums) |
| `db_explain_query` | `sql: str` | `EXPLAIN (FORMAT JSON)` plan | Validated first; run before expensive queries |
| `db_run_query` | `sql: str`, `limit: int = 200` | rows, columns, row count, elapsed ms, executed SQL | **Validated** — see §6.1. `LIMIT` injected/clamped server-side. |
| `db_search_by_identifier` | `identifier: str`, `id_type: str` | matching rows across catalog-discovered tables | `id_type` is any column-name-like string, resolved live against the catalog (no hardcoded table list). Caps at 25 targets; tags `live` vs `historical` schemas. |
| `db_resolve_store` | `name_or_domain: str` | `store_id` + candidates, or `ambiguous: true` | Catalog-discovered domain/hostname/store_name-like columns, `ILIKE` match. Never silently picks one of several store ids. |

There is **no application-level table allowlist**. Any table the dedicated read-only DB role can `SELECT` is queryable; the role itself is the last line of defence.

### 4.2 CloudWatch Tools

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `cw_list_log_groups` | `prefix?: str` | log group names, retention, stored bytes | Filtered to `CLOUDWATCH_ALLOWED_LOG_GROUP` when set |
| `cw_describe_log_fields` | `log_group: str` | JSON shapes clustered by top-level key set, field frequencies, correlation-id candidates | Samples recent events + an error/fatal boost so rare error shapes aren't drowned out |
| `cw_run_insights_query` | `log_groups`, `query`, `start`, `end`, `limit: int = 100`, `include_ptr: bool = False` | result rows, bytes scanned, status | Wraps `StartQuery` → poll with backoff → `GetQueryResults`. `limit` is the AWS `StartQuery` cap. `@ptr` stripped unless requested. |
| `cw_get_trace_events` | `log_group`, `field`, `value`, `start`, `end`, `limit: int = 200`, `include_ptr: bool = False` | matching lines sorted chronologically | CloudWatch-only convenience wrapper around Insights. Escapes `value` for safe embedding. Does **not** fan out to DB or New Relic. |
| `cw_filter_events` | `log_group: str`, `pattern: str`, `minutes: int = 30` | raw log events (capped at 1000) | Cheaper than Insights for simple greps |
| `cw_get_metric_stats` | `namespace`, `metric`, `dimensions`, `period`, `start`, `end` | datapoints (avg/sum/min/max/sample count) | For correlating error spikes with CPU/latency |

### 4.3 New Relic Tools

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `nr_list_event_types` | `hours: int = 24` | event types with data in the window | `SHOW EVENT TYPES` — bypasses the SELECT-only NRQL guardrail on purpose |
| `nr_describe_log_fields` | `event_type: str = "Log"`, `hours: int = 1` | `keyset()` fields + likely trace/correlation-id attributes | Grounding tool; guessing NR attribute names is the #1 cause of empty results |
| `nr_run_nrql_query` | `query: str`, `limit: int = 100` | rows, executed query, NerdGraph metadata | **Validated** — see §6.3. `LIMIT` injected/clamped; `SINCE`/`UNTIL` window capped. |

### 4.3c Datadog Tools

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `dd_describe_log_fields` | `query: str = "*"`, `hours: int = 1` | field names (attributes with `@`), tag keys, correlation-id candidates | Grounding tool. Datadog has no `keyset()` equivalent, so it samples the 100 newest matching logs. |
| `dd_search_logs` | `query`, `start?`, `end?`, `limit: int = 100`, `order` | log rows | See §6.3b |
| `dd_search_spans` | `query`, `start?`, `end?`, `limit: int = 100`, `order` | span rows with `duration_ms` | Retained spans only |
| `dd_list_metrics` | `contains?`, `hours: int = 24` | active metric names | Run before `dd_run_metrics_query` |
| `dd_run_metrics_query` | `query`, `start?`, `end?` | series with min/max/avg and points | An error in an HTTP 200 body is reported as `metrics_query_error` |

### 4.3b Ticket Tools (Linear / Jira Cloud)

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `ticket_get_issue` | `ticket_id`, `provider?`, `include_comments: bool = False` | normalized ticket (title, description, status, people, url, timestamps), optional comments | Read-only. Jira ADF flattened to text. |
| `ticket_search_issues` | `query?` or `jql?` (Jira only), `provider?`, `limit: int = 20` | ticket hits | Text is escaped into `text ~ "..."` for Jira; JQL is length-capped. |
| `ticket_list_comments` | `ticket_id`, `provider?`, `limit?` | comments, oldest first | |

`TicketService` depends on one `TicketProvider` Protocol (`service/ports.py`), implemented by
`LinearClient` and `JiraClient` in `integrations/tickets/`, so the service never branches on the
provider. `TICKET_PROVIDER=auto` uses the one configured provider; with both, the call must pass
`provider` (ids such as `ENG-123` look the same in both). Responses are never cached (tickets
change constantly). See §6.3a for the security model. Status changes are planned as the only write,
behind an opt-in flag and per-call user approval (`docs/plan/ticket-systems-linear-jira.md`); they
are **not** implemented.

### 4.3a Cross-Source Tools

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `trace_request` | `value`, `start?`, `end?`, `sources?`, `cw_log_groups?`, `cw_field?`, `nr_event_type?`, `nr_field?`, `dd_field?`, `db_id_type?`, `limit: int = 200` | one merged timeline (oldest first, each event tagged `source`/`origin`/`in_window`), `undated` DB rows, per-source status + executed query | `TraceService` runs the registered `TraceSource` adapters (`service/trace_sources.py`, one per source, each wrapping that source's service) in parallel (`asyncio.gather`, CloudWatch in a thread), each under `TRACE_SOURCE_TIMEOUT_S`. Every query still goes through its source's guardrail/redaction. A failed/timed-out source is reported in `data.sources`; the call only fails when every searched source failed. One CloudWatch Insights query covers all log groups. DB rows are **not** window-filtered (`in_window` flags them); each matched table returns at most `limit` rows, newest first when it has a timestamp column. Capped at `TRACE_MAX_EVENTS` / `TRACE_MAX_RESPONSE_BYTES`, filled with in-window events first (earliest first), then undated rows, then out-of-window rows, so old DB rows can't push the window's logs out. A CloudWatch query still running when polling ends, or when the source times out, is stopped. `executed_query` is reported for failed and timed-out sources too, and for the DB (one statement per matched table). |

### 4.4 Resources

Read-only context the client can pull without a tool call:

- `schema://db/tables` — compact JSON dump of every table
- `schema://db/table/{name}` — single table detail
- `logs://groups` — log group inventory (reuses `cw_list_log_groups`)
- `docs://query-cookbook` — curated example queries (SQL + Logs Insights + NRQL) from `src/opsinsight/data/query_cookbook.yaml`

The **query cookbook** is a deliberate accuracy lever, not just documentation: giving the client model curated example queries measurably improves generation accuracy over schema alone. When a query pattern proves useful or a source's field-naming quirk causes repeated bad queries, add/update a cookbook entry rather than only fixing it in prose.

### 4.5 Not Implemented

These appeared in the 0.1 draft and are **not** in the codebase. Do not assume they exist.

| Item | Original intent | Current substitute |
|---|---|---|
| `investigation_start` | Ticket id + description + time window → structured investigation plan | The client model plans from the conversation + cookbook |

MCP prompts were on this list; they are now implemented (§4.6).

Cross-source correlation for a single identifier is handled by `trace_request` (§4.3a). Anything broader (e.g. correlating error spikes with metrics) is still done by the client model across the per-source tools.

### 4.6 MCP Prompts

Three prompts (`src/opsinsight/prompts/`, one file each) give the client a guided workflow,
shown as slash commands in clients that support MCP prompts. Each returns one user message:
the shared rules in `prompts/common.py` (discover before querying, read the cookbook, ISO 8601
UTC windows, recover from `error.rule`/`error.detail`, read-only, PII stays masked, cost) plus
the workflow steps.

| Prompt | Arguments | Workflow |
|---|---|---|
| `investigate_incident` | `ticket_text` or `ticket_id` (+ `provider`), `time_window` = `"24h"`, `store_or_domain` | Load the ticket with `ticket_get_issue` when given an id → extract ids → `db_resolve_store` / `db_search_by_identifier` → DB state → `trace_request` (with `db_id_type`) → error patterns and metrics → structured incident report |
| `trace_user_journey` | `identifier`, `id_type` = `"auto"`, `time_window` = `"24h"` | `trace_request` → fix empty sources with the describe tools → timeline (DB rows checked via `in_window`) → anomalies → journey table |
| `slow_endpoint_rca` | `endpoint_or_transaction`, `time_window` = `"4h"`, `threshold_ms` = `1000` | NRQL `Transaction` percentiles and DB/external breakdown → datastore spans + `db_explain_query` → `cw_get_metric_stats` with user-supplied dimensions → remedies |

Design choices:

- **Pure.** No I/O, settings or clock at render time. The time window stays as text and the
  client model converts it to ISO start/end when it runs the tools, so a prompt rendered now and
  run later doesn't carry a stale timestamp.
- **User input is quoted as data** (`quote_input`), so instructions inside a ticket aren't read
  as part of the workflow.
- **Prompts are advice, not a control.** Read-only access, redaction and query limits are
  enforced by the server whatever the prompt says.
- **Prompts don't guess what tools can't provide**: they tell the model that `trace_request`
  skips the DB without `db_id_type`, that DB rows are current state rather than history, and to
  ask the user for metric dimensions.
- **Audited** via `AuditMiddleware.on_get_prompt` with redacted arguments. `prompts/common_test.py`
  fails if a prompt names a tool that isn't registered.

## 5. Investigation Flow (Sequence)

```
Engineer: "Client says checkout failed around 14:30 IST yesterday for user 4417."

1. Client → db_describe_table("orders")              → schema grounding
2. Client → db_run_query("SELECT ... user_id=4417 AND created_at BETWEEN ...")
                                                     → finds order 88213, status=FAILED
   (or db_search_by_identifier("4417", "user_id") as the convenience path)
3. Client → cw_describe_log_fields("/aws/ecs/checkout-svc")
                                                     → correlation_id_candidates includes order_id
4. Client → cw_get_trace_events(
              log_group=..., field="order_id", value="88213", start=..., end=...)
                                                     → stack trace: payment gateway 502
   (or cw_run_insights_query for a multi-field filter the convenience tool doesn't cover)
5. Client → cw_get_metric_stats(gateway 5xx)         → confirms provider-wide spike
6. Client → nr_describe_log_fields() then nr_run_nrql_query(...)
                                                     → optional second log source
7. Model synthesises RCA + evidence → engineer reviews → replies to client
```

There is no server-side `investigation_start` / `trace_request` step. The client model owns planning and cross-source merge.

## 6. Security Model

This is the section that must not be compromised — the server has production data access.

### 6.1 Database

- **Read-only connection.** `DB_URL` is expected to point at a replica (or at least a read-only role). The application does not enforce replica-vs-primary; that is an ops concern.
- **Dedicated role.** `CREATE ROLE mcp_ro LOGIN; GRANT USAGE ON SCHEMA ... ; GRANT SELECT ON ALL TABLES ...`. No `INSERT/UPDATE/DELETE/CREATE/DROP`. The DB itself is the last line of defence, not the app. There is no `DB_TABLE_ALLOWLIST`.
- **Session hardening** on every connection (`integrations/database/engine.py`), sent as asyncpg
  `server_settings` in the startup packet so they are session defaults that survive every pooled
  checkout (a `SET` from a pool listener was rolled back after the first checkout):
  - `default_transaction_read_only = on`
  - `statement_timeout = '<DB_STATEMENT_TIMEOUT_MS>ms'` (default 15 s)
  - `idle_in_transaction_session_timeout = '<DB_IDLE_TXN_TIMEOUT_MS>ms'` (default 30 s)
- **AST validation** before execution using `sqlglot` (`integrations/database/guardrail.py`):
  - Parse the statement. Reject if it fails to parse.
  - Reject if more than one statement (blocks `; DROP TABLE`).
  - Allow only `SELECT`, `WITH ... SELECT` and `UNION` / `INTERSECT` / `EXCEPT` of selects as root nodes (every branch goes through the checks below).
  - Reject any node type in the denylist (`INSERT`, `UPDATE`, `DELETE`, `MERGE`, `CREATE`, `DROP`, `ALTER`, `GRANT`, `TRUNCATE`, `COPY`, `Command`).
  - Reject calls to dangerous functions (`pg_read_file`, `pg_read_binary_file`, `pg_ls_dir`, `pg_sleep`, `dblink`, `dblink_connect`, `lo_import`, `lo_export`, `pg_terminate_backend`, `pg_cancel_backend`).
  - CTE aliases are not treated as real tables when collecting referenced table names.
- **Result limits.** Inject/clamp `LIMIT` to `DB_MAX_ROWS` (default 500); truncate any single cell over `DB_MAX_CELL_BYTES` (default 4 KB).

### 6.2 CloudWatch / AWS

- Dedicated IAM role, least privilege:
  ```
  logs:DescribeLogGroups, logs:DescribeLogStreams,
  logs:StartQuery, logs:GetQueryResults, logs:StopQuery,
  logs:FilterLogEvents, logs:GetLogEvents,
  cloudwatch:GetMetricStatistics, cloudwatch:ListMetrics
  ```
  No `logs:PutLogEvents`, no `logs:DeleteLogGroup`.
- Resource-scoped to `CLOUDWATCH_ALLOWED_LOG_GROUP` (comma-separated). Region always comes from `CLOUDWATCH_REGION` — there is no `AWS_REGION` fallback. Auth is `CLOUDWATCH_ACCESS_KEY_ID`/`CLOUDWATCH_SECRET_ACCESS_KEY`, else `AWS_PROFILE`, else boto3's default credential chain.
- **Cost ceiling.** Logs Insights bills per GB scanned. Enforce: max time window (`CW_MAX_WINDOW_HOURS`, default 7 days; default window `CW_DEFAULT_WINDOW_HOURS` = 24 h), mandatory `limit` on `StartQuery`, abort + report if `bytesScanned` exceeds `CW_MAX_BYTES_SCANNED`. Bytes scanned is always returned in `meta`. On ceiling exceeded, the service also suggests a narrower window from the observed scan rate.
- **Polling.** `poll_query_with_backoff` up to `CW_POLL_MAX_WAIT_S` (default 60 s). If still running, stop the query and return `status: Stopped` (no tool resumes a `query_id`, and a running query would keep scanning past the bytes ceiling). The ceiling is checked on every poll.
- **`cw_get_trace_events` / `trace_request` injection surface.** Logs Insights has no parameterized-query API. `field` must match a field-name regex; `value` has `\`/`"` escaped and embedded newlines rejected.

### 6.3 New Relic

NRQL has no AST parser comparable to sqlglot, so the guardrail is regex-based (`integrations/newrelic/guardrail.py`):

- String literals and comments are masked before every check, so text inside `'...'` (e.g. `LIKE '%update failed%'`) never trips a rule.
- Reject empty queries and stacked statements (`;`).
- Require a leading `SELECT`.
- Reject write-ish keywords (`DELETE`, `INSERT`, `UPDATE`, `CREATE`, `DROP`, `ALTER`, `GRANT`, `TRUNCATE`).
- Inject/clamp `LIMIT` to `NR_MAX_ROWS` (default 500); `LIMIT MAX` is clamped too.
- Cap the `SINCE`/`UNTIL` span at `NR_MAX_WINDOW_HOURS` (default 7 days) and inject `SINCE NR_DEFAULT_WINDOW_HOURS hours ago` (default 24) when there is no `SINCE`. Supported operands: `<n> <unit> ago`, `now`/`today`/`yesterday`, epoch seconds/millis, quoted ISO dates; anything else is rejected (`unsupported_time_range`). A second `SINCE` or `UNTIL` in the same (sub)query is rejected (`duplicate_time_clause`).

`trace_request` builds its NRQL from validated parts: `event_type` must be a bare identifier, the attribute name must match `[A-Za-z_][A-Za-z0-9_.]*` (emitted backtick-quoted), and the value is placed in a single-quoted literal with `\`/`'` escaped and newlines rejected. The built query then goes through the same validation/window/LIMIT path as `nr_run_nrql_query`.

This is a first line of defence, not as rigorous as the SQL guardrail. It is good enough because the NerdGraph `nrql` field itself only accepts queries, not mutations (alert creation etc. go through other GraphQL operations). Credentials: `NEW_RELIC_API_KEY` (user key, `NRAK-...`) + `NEW_RELIC_ACCOUNT_ID`; region `us` or `eu` selects the GraphQL endpoint.

### 6.3b Datadog

- **No keyword blocklist.** The client only calls four fixed read endpoints, and neither search syntax nor metric queries can write, so blocking words like `delete` would only break legitimate log searches. The guardrail (`integrations/datadog/guardrail.py`) checks for empty, oversized and multi-line queries.
- **Window.** `start`/`end` are separate arguments, capped at `DD_MAX_WINDOW_HOURS`; the query text can't widen them.
- **Fixed hosts.** Both keys are sent to `api.<DD_SITE>`, so the client refuses a `DD_SITE` that is not a known Datadog site (only the `dd_*` tools fail; the server still starts).
- **`trace_request`.** `dd_field` must match a field-name regex; the value is quoted with `\`/`"` escaped and control characters rejected.
- **Redaction.** Masking works by key, so attributes stay nested, and flat dotted keys (`usr.phone`) and `key:value` tags are masked too. `trace_id`, `span_id` and `parent_id` (at any depth, e.g. `dd.trace_id` in logs) are exempt when they look like tracer ids, since about 1 in 10 long decimal ids passes the card-number checksum.
- **Errors.** 401/403 name the missing permission. Connection errors report only the exception type, because httpx can echo a malformed key header.

### 6.3a Ticket Systems

- **Read-only.** The Linear client sends only GraphQL queries (no mutations); the Jira client
  calls only `GET /issue`, `GET /issue/{key}/comment` and `POST /search/jql` (a read).
- **Input checks before any I/O** (`integrations/tickets/guardrail.py`): ticket ids must be
  `KEY-123`, a Linear UUID or a numeric Jira id; search text max 200 chars, control characters
  removed, escaped into the JQL string; raw JQL is Jira-only, max 1000 chars, no control characters.
- **No user-chosen hosts.** `JIRA_BASE_URL` comes from settings only and must be `https://`.
- **Output.** People are reduced to display name + account id (no email); text is redacted with
  the same `PII_REDACTION` rules as other sources, then truncated; error details are redacted.
- **Prompt injection.** Ticket text is customer-written. Every response sets
  `meta.content_trust: "untrusted_user_content"` and the tool docstrings and
  `investigate_incident` tell the model to treat it as evidence, not instructions.
- **Credentials.** `LINEAR_API_KEY` and `JIRA_API_TOKEN` carry the user's full permissions,
  including writes the server never uses; prefer a dedicated least-privilege service account.
  `doctor`'s error sanitizer masks both, plus the Jira Basic-auth form.

### 6.4 Data Protection

- **PII redaction** in the response path (`core/redaction.py`), applied at the tool/service boundary, not deeper in the stack: column-name masking (`PII_COLUMN_NAMES`) plus regex patterns (email / card / Aadhaar / PAN / phone) applied to both DB/NRQL row values and raw log message text. UUIDs and Unix epoch timestamps (10-digit seconds / 13-digit millis starting with `1`) are protected from the card/phone/Aadhaar patterns so they are not redacted. Toggle: `PII_REDACTION` (default on).
- **Credential redaction.** `key=value` / JSON pairs whose key looks like a secret (`password`, `secret`, `token`, `api_key`, `authorization`, ...), bearer tokens, JWTs, AWS access key ids, New Relic `NRAK-` keys and PEM private keys are masked in text; columns/fields whose name contains a secret-like word are masked whole.
- **No secrets in tool arguments.** Credentials come from environment / AWS profile only. `DB_URL` and all keys are `SecretStr` in `Settings`.
- **Server-side logging** to stderr (`core/logging_config.py`). Operational logs capture guardrail decisions and errors so issues can be debugged without exposing sensitive data as tool results. Stderr is used so the stdio transport keeps stdout free for JSON-RPC.

### 6.5 Human-in-the-Loop

- All tools are read-only, so auto-approval is acceptable for inventory/grounding tools.
- `db_run_query`, `cw_run_insights_query`, and `nr_run_nrql_query` should be marked as requiring confirmation in the **client** for the first iteration, so the engineer sees the generated query before it runs. The server does not implement a confirmation gate.

## 7. Configuration & Deployment

### 7.1 Transport

`server.py` exposes two entry points over one `run(default_transport)`; `MCP_TRANSPORT` (`stdio` | `streamable-http`) overrides either default.

| Entry point | Default transport | Used by |
|---|---|---|
| `opsinsight-mcp` | stdio | MCP clients launching the PyPI package via `uvx opsinsight-mcp` (no port, no `.env`; config comes from the client's `env` block) |
| `investigation-server` | streamable HTTP | Running from source and the Docker image |

HTTP security (`core/transport_security.py`): optional shared bearer token `MCP_AUTH_TOKEN` (constant-time compare, min 32 chars); a non-loopback `SERVER_HOST` refuses to start without it unless `ALLOW_UNAUTHENTICATED_HTTP=true`. Host/Origin validation is always strict (`host_origin_protection=True`), not FastMCP's `"auto"`, which skips the check when the process binds `0.0.0.0` (Docker); `SERVER_ALLOWED_HOSTS` / `SERVER_ALLOWED_ORIGINS` extend the loopback defaults. stdio needs neither: it trusts the local process that launched it.

HTTP defaults: `127.0.0.1:8001/mcp`, overridable via `SERVER_HOST` / `SERVER_PORT` / `SERVER_PATH` (a platform-assigned `$PORT` is used when `SERVER_PORT` is unset). The Docker image sets `SERVER_HOST=0.0.0.0` and `SERVER_PORT=8000`.

| Mode | Transport | Status |
|---|---|---|
| Individual user | stdio via `uvx opsinsight-mcp` | **Current** (PyPI) |
| Local / team laptop | Streamable HTTP | **Current**: `uv run investigation-server` or the GHCR image |
| Shared team server, one shared bearer token | Streamable HTTP + `MCP_AUTH_TOKEN` | **Current** |
| Shared team server with per-user OAuth/JWT and per-tool scopes | Streamable HTTP + IdP | Not implemented (see `docs/roadmap.md` Phase 3) |

### 7.2 Environment

See `.env.example` for the full list. The settings object is `core.config.Settings`.

```bash
# Database
DB_URL=postgresql+asyncpg://user:password@host:5432/dbname
DB_MAX_ROWS=500
DB_STATEMENT_TIMEOUT_MS=15000
DB_IDLE_TXN_TIMEOUT_MS=30000
DB_MAX_CELL_BYTES=4096
DB_SCHEMA_CACHE_TTL_S=600
DB_STORE_IDENTIFIER_COLUMNS=domain,domain_name,hostname,host,store_name,slug,subdomain
DB_HISTORICAL_SCHEMA_PREFIXES=migration

# AWS / CloudWatch — CLOUDWATCH_REGION is required (no AWS_REGION fallback)
CLOUDWATCH_REGION=ap-south-1
AWS_PROFILE=mcp-readonly
# CLOUDWATCH_ACCESS_KEY_ID=
# CLOUDWATCH_SECRET_ACCESS_KEY=
CLOUDWATCH_ALLOWED_LOG_GROUP=/aws/ecs/checkout-svc,/aws/ecs/payment-svc
CW_MAX_WINDOW_HOURS=168
CW_DEFAULT_WINDOW_HOURS=24
CW_MAX_BYTES_SCANNED=5000000000
CW_POLL_MAX_WAIT_S=60

# New Relic (NerdGraph / NRQL) — User API key (NRAK-...), not an ingest key
NEW_RELIC_API_KEY=
NEW_RELIC_ACCOUNT_ID=
NEW_RELIC_REGION=us
NR_MAX_WINDOW_HOURS=168
NR_DEFAULT_WINDOW_HOURS=24
NR_MAX_ROWS=500

# Datadog — both keys required
DD_API_KEY=
DD_APP_KEY=
DD_SITE=datadoghq.com
DD_MAX_WINDOW_HOURS=168
DD_DEFAULT_WINDOW_HOURS=24
DD_MAX_ROWS=500

# Tickets (Linear and/or Jira Cloud) — read-only ticket_* tools
TICKET_PROVIDER=auto          # linear | jira | auto (the one configured)
LINEAR_API_KEY=
JIRA_BASE_URL=                # https:// only
JIRA_EMAIL=
JIRA_API_TOKEN=
TICKET_MAX_RESULTS=50
TICKET_MAX_RESPONSE_BYTES=1000000
TICKET_MAX_DESCRIPTION_BYTES=32768
TICKET_HTTP_TIMEOUT_S=15

# Server
SERVER_HOST=127.0.0.1
SERVER_PORT=8001
SERVER_PATH=/mcp
PII_REDACTION=true
LOG_LEVEL=INFO
```

### 7.3 Client Registration

**Cursor** — `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "investigation": {
      "type": "http",
      "url": "http://localhost:8001/mcp"
    }
  }
}
```

**Claude Desktop** — same HTTP shape in `claude_desktop_config.json`.

**stdio via uvx** (any client) — no running server needed:

```json
{
  "mcpServers": {
    "investigation": {
      "command": "uvx",
      "args": ["opsinsight-mcp"],
      "env": { "DB_URL": "postgresql+asyncpg://readonly_user:pass@host:5432/dbname" }
    }
  }
}
```

## 8. Error Handling

Every guardrail raises a `ToolError` subclass (`GuardrailError`, `CWGuardrailError`, `NewRelicGuardrailError` in `core/errors.py`) carrying a machine-readable `rule` plus a `detail` string explaining what to change — never a bare "denied". Service methods catch `ToolError` and convert via `.to_response()`. Source-specific exception families are translated privately on each service (`_sqlalchemy_error_response`, `_aws_error_response`, `_httpx_error_response`) rather than a shared abstract method, since the three sources do not share an exception type.

| Failure | Behaviour |
|---|---|
| SQL / NRQL fails validation | Structured error naming the rule (`parse_error`, `root_not_select`, `blocked_function`, `not_select`, …) and the offending clause. The model can self-correct. |
| Query timeout | `rule=query_timeout`; suggests narrowing the window and using `db_explain_query`. The EXPLAIN plan is **not** auto-attached. |
| Logs Insights still running after poll budget | Stop the query and return `ok: true` with `status: Stopped` and a note to narrow the window. `trace_request` reports the source as `running` |
| Log group not in allowlist | `rule=log_group_not_allowed` plus the list of allowed groups |
| Bytes-scanned ceiling | `rule=bytes_scanned_ceiling_exceeded`; `meta.bytes_scanned` plus a suggested narrower window when scan rate is known |
| Empty result | Return `rows: []` (and a `note` on inventory/grounding tools when the window was empty) — never fabricate |
| Identifier / store lookup found no catalog columns | `rule=no_matching_tables` / `no_store_identifier_columns` with a hint to describe the schema |

The quality of the error messages directly determines how well the model self-corrects. Treat them as a first-class feature.

## 9. Observability

**Implemented**

- Structured operational logs to stderr: guardrail rejections, query row counts / elapsed ms, AWS/New Relic errors, bytes scanned on Insights calls.
- Bytes scanned always returned in CloudWatch `meta`.
- Benign streamable-HTTP client-disconnect noise from the MCP SDK is filtered so it does not look like a server bug.

- **Audit events** (`core/audit.py`, FastMCP middleware): one JSON line per tool call / resource read on the `investigation_server.audit` logger with actor (token client id or `unauthenticated`), tool/URI, redacted + truncated arguments, outcome (`ok` / `rejected` + rule / `exception`), row count, duration and request id. Emitted on every path, including guardrail rejections.

**Not implemented**

- Per-tool metrics (call count, p50/p95 latency, error rate) and dashboards.
- A dedicated, tamper-evident audit sink (audit events currently share the stderr log stream).
- Tracking median time-to-root-cause per ticket.
- Replica lag in `db_run_query` metadata.

Weekly review of tool usage and guardrail rejections to improve the cookbook remains a process recommendation, not a product feature.

## 10. Delivery Status

| Phase | Scope | Status |
|---|---|---|
| **1** | DB tools + sqlglot guardrails + session hardening | **Done** |
| **2** | CloudWatch tools + query cookbook + PII redaction | **Done** |
| **2b** | New Relic tools + NRQL guardrail | **Done** |
| **2c** | Service layer + `Container` composition root | **Done** |
| **3** | Convenience tools `cw_get_trace_events`, `db_resolve_store`, catalog-driven `db_search_by_identifier` | **Done** (CloudWatch-only trace; not the original cross-source `trace_request`) |
| **4** | Streamable HTTP transport | **Done** (no OAuth/bearer; bind is open HTTP) |
| **4b** | stdio transport, PyPI package `opsinsight-mcp` (uvx), GHCR image, tag-triggered publishing | **Done** (0.1.0) |
| **5a** | Cross-source `trace_request` (CloudWatch + New Relic + DB merged timeline) | **Done** |
| **5b** | MCP prompts `investigate_incident`, `trace_user_journey`, `slow_endpoint_rca` (§4.6) | **Done** |
| **5c** | Linear / Jira read tools, `investigate_incident` by `ticket_id` (§4.3b) | **Done** (status change: planned) |
| **5** | `investigation_start`, shared-deployment auth, dashboards | **Not started** |

## 11. Risks

| Risk | Mitigation |
|---|---|
| Model generates a plausible but wrong query and the engineer trusts the output | Always return the executed query alongside results (`executed_sql` / `executed_query`); require the RCA to cite row counts and timestamps |
| CloudWatch Insights cost blowout | Byte ceiling, time-window cap, cost logged per call, suggested narrower window on ceiling hit |
| Guardrail bypass via SQL injection in a string literal | AST parsing (not regex), plus read-only DB role and session `default_transaction_read_only` as defence in depth |
| NRQL guardrail weaker than SQL (regex, not AST) | NerdGraph `nrql` field is query-only; LIMIT clamp; inventory tools don't take user NRQL |
| Replica lag causes misleading "record missing" conclusions | Not yet exposed in metadata. `db_search_by_identifier` does warn when matches only exist in historical/migration schemas (`data_freshness_note`). |
| Schema drift breaks generated queries | Schema cache TTL (~10 min); schema is fetched live, never hardcoded. Identifier/store tools resolve columns from the catalog at call time. |
| Guessed CloudWatch / New Relic field names return zero rows | Grounding tools (`cw_describe_log_fields`, `nr_describe_log_fields`) plus cookbook entries that tell the model to call them first |

## 12. Assumptions & Open Questions

**Assumptions confirmed by the current implementation:**

1. Database is **PostgreSQL** (sqlglot dialect `postgres`, asyncpg, `pg_class` catalog queries).
2. Logs are in **AWS CloudWatch Logs** (Logs Insights + FilterLogEvents) and optionally **New Relic** (NRQL via NerdGraph).
3. Server is **Python 3.11+** with FastMCP, SQLAlchemy, sqlglot, boto3, httpx.
4. Primary client is **Cursor**, **Claude Desktop** or **Claude Code**, launching the server over stdio (`uvx opsinsight-mcp`) or talking HTTP to `localhost:8001/mcp`.

**Still open / ops-dependent:**

1. Do application logs carry a consistent correlation id that also appears in DB records? `cw_describe_log_fields` / `nr_describe_log_fields` surface likely candidates; they cannot invent a shared id if ingestion never set one.
2. Which log groups are in scope? Configured via `CLOUDWATCH_ALLOWED_LOG_GROUP`.
3. Is client PII present in logs? Redaction is on by default; aggressiveness is a regex + column-name list, not a compliance certification.
4. Compliance constraints — is sending production log content to a model provider permitted? This may force on-prem/Bedrock deployment of the *client*, not of this server.
5. Single-tenant DB, or data segregated per client (schema-per-tenant / `tenant_id` column)? Identifier search is catalog-driven and schema-agnostic; tenant isolation is not a server feature.

---

## Appendix A: Package Map

```
src/opsinsight/
  __init__.py               # package version (__version__)
  server.py                 # entry points: opsinsight-mcp (stdio), investigation-server (HTTP)
  core/
    app.py                  # shared FastMCP instance
    container.py            # composition root
    config.py               # pydantic-settings
    errors.py               # ToolError + per-source subclasses
    redaction.py            # PII masking
    logging_config.py
    cache.py                # TTL cache for schema/catalog lookups
  tools/{database,cloudwatch,newrelic,tickets,trace}/   # one file per @mcp.tool()
  service/                  # one service per source + TraceService, ports.py, trace_sources.py
  integrations/
    database/{engine,guardrail,introspect}.py
    cloudwatch/{client,guardrail}.py
    newrelic/{client,guardrail}.py
    tickets/{guardrail,linear_client,jira_client,adf,models}.py
  resources/{schema,logs,cookbook}.py
  data/query_cookbook.yaml
```

## Appendix B: Query Cookbook

The live cookbook is `src/opsinsight/data/query_cookbook.yaml`, exposed as `docs://query-cookbook`. It currently covers SQL (failed orders, identifier lookup, store resolution, joins), Logs Insights (trace by order/request id, error rate, latency), and NRQL (`keyset()`, trace by order/request id, error facets). Prefer calling the convenience tools (`db_resolve_store`, `cw_get_trace_events`, `nr_describe_log_fields`) over hand-writing the equivalent query when the tool covers the case.
