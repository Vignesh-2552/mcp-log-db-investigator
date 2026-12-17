# Architecture Issues

**Date:** 17 December 2026  
**Branch reviewed:** `fix/redaction-redos-and-sql-guardrail-gaps`  
**Scope:** as-built layout, layering, guardrails, redaction, cache, packaging, and the docs that describe them.

This is a findings list, not a design spec. The intended architecture lives in [`design.md`](design.md), [`code-structure.md`](code-structure.md), [`../CLAUDE.md`](../CLAUDE.md), and [`../AGENTS.md`](../AGENTS.md). Each issue below names the code, the failure, and the fix. Status is **open** until a change lands with a test.

Severity:

| Level | Meaning |
|---|---|
| High | A documented safety control is missing or owned by the wrong layer |
| Medium | Layering, cache, contract, or docs drift that will cause the next change to skip a control |
| Low | Real gap, narrower blast radius |

---

## Summary

The server still has a sound read-only shape: thin tools, one service per source, a composition root, and query validation before execution. The open issues are incomplete enforcement on a few entry points, redaction living in the catalog I/O layer, a split cache, and docs that still describe the pre-`tests/` layout.

| ID | Severity | Title | Status |
|---|---|---|---|
| A1 | High | `db_describe_table` skips `BLOCKED_TABLES` | Open |
| A2 | High | Sample / search / resolve redact in `introspect`, not in `DatabaseService` | Open |
| A3 | Medium | Catalog injection ignores `engine_factory` | Open |
| A4 | Medium | Two schema caches, two TTLs, process-wide settings | Open |
| A5 | Medium | Layering leaks at tools, resources, guardrails, and clients | Open |
| A6 | Medium | Published tool `limit` bounds ignore settings | Open |
| A7 | Medium | `resolve_store` skips `rows_from_result` | Open |
| A8 | Medium | Tests moved; packaging and agent docs did not | Open |
| A9 | Medium | `docs/design.md` and `docs/security-audit.md` are stale | Open |
| A10 | Low | Explain plans, column defaults, and non-dict NRQL rows skip redaction | Open |
| A11 | Low | Shared bearer token, no per-tool scopes (accepted risk) | Accepted |
| A12 | Low | Replica lag is absent from `db_run_query` metadata | Open |

Suggested fix order: A1, A2, A3, A4, A8/A9, then A5–A7 and A10.

---

## What is in good shape

- `tools/*` bodies are one call into a service via `get_container()`.
- User SQL, NRQL, Insights queries, ticket ids, and search text go through per-source guardrails before I/O.
- `TraceService` talks to `TraceSource` adapters that wrap services, so `trace_request` still hits each source's guardrail, redaction, and limits.
- HTTP auth fails closed on a non-loopback `SERVER_HOST` without `MCP_AUTH_TOKEN`.
- DB sessions send `default_transaction_read_only`, statement timeout, and idle-in-transaction timeout as asyncpg `server_settings`.
- Ticket responses stay uncached and set `meta.content_trust: "untrusted_user_content"`.
- `run_query` redacts, then caps, then returns.

---

## A1 — High: `db_describe_table` skips the blocked-table check

**Where**

- `src/opsinsight/integrations/database/guardrail.py` (`check_table_allowed`)
- `src/opsinsight/integrations/database/introspect.py` (`describe_table`, lines 124–129)
- `src/opsinsight/integrations/database/introspect.py` (`sample_rows`, line 160 — the check is present here)
- `src/opsinsight/resources/schema.py` (`schema://db/table/{name}` calls `describe_table`)

**What happens**

`check_table_allowed()` says every path that reads a caller-named table must call it. `validate_sql` and `sample_rows` do. `describe_table` splits the name and calls SQLAlchemy `inspect()` with no blocked-table check.

`list_tables` hides `pg_catalog`, so inventory does not advertise these relations. A caller who already knows the name can still run `db_describe_table("pg_shadow")` or read `schema://db/table/pg_stat_activity` and receive columns, types, nullability, and defaults.

**Fix**

Call `check_table_allowed(name)` in `describe_table`, the same way `sample_rows` does. Add a test that `pg_shadow` and `pg_stat_activity` return `blocked_table`. Update the `db_describe_table` docstring so it names the refusal.

---

## A2 — High: sample / search / resolve redact in the catalog, not in the service

**Where**

- `src/opsinsight/service/database_service.py` `sample_rows` (lines 173–187), `search_by_identifier` (234–258), `resolve_store` (260–278)
- `src/opsinsight/service/database_service.py` `run_query` (line 217) — this path redacts on the service
- `src/opsinsight/integrations/database/introspect.py` lines 170, 367, 519 — `redact_rows` lives here today

**What happens**

The project rule is: redact at the service boundary, then cap, then return. `run_query` follows it. The three catalog-backed row tools cap in the service and rely on `introspect` to have already masked PII.

`DatabaseService` injects `catalog`. A fake catalog, or a later catalog implementation that forgets `redact_rows`, returns unredacted rows and the service ships them. Production `introspect` currently masks; `test_db_sample_rows_masks_pii` covers that integration path. The service unit tests do not pin redaction on these three methods.

**Fix**

After the catalog returns, call `redact_rows` in `DatabaseService` for `sample_rows`, `search_by_identifier`, and `resolve_store`, then `_cap_rows`. Keep catalog redaction only if it is treated as defense in depth; the service must still redact. Add a unit test with an injected catalog that returns an email and assert the service masks it.

---

## A3 — Medium: catalog injection ignores `engine_factory`

**Where**

- `src/opsinsight/service/database_service.py` constructor (`engine_factory`, `catalog`)
- `src/opsinsight/integrations/database/introspect.py` (`get_engine(settings)` on every catalog method)

**What happens**

A fake engine injected into `DatabaseService` affects `run_query` and `explain_query`. Catalog methods (`list_tables`, `describe_table`, `sample_rows`, search, resolve) call `get_engine(settings)` themselves. Several service tests still `monkeypatch.setattr(introspect, ...)`, which works around the constructor seam.

**Fix**

Pass the engine, or the engine factory, into catalog methods. Keep fakes on the constructor. Stop patching the `introspect` module in service tests.

---

## A4 — Medium: two schema caches with different TTLs and settings

**Where**

- `src/opsinsight/service/database_service.py` (`ResponseCache`, `CACHE_METADATA_TTL_S`)
- `src/opsinsight/integrations/database/introspect.py` (`@ttl_cache(..., ttl_seconds=lambda: get_settings().db_schema_cache_ttl_s)`)

**What happens**

`list_tables` and `describe_table` are cached twice:

1. The service response cache, keyed by DSN and `pii_redaction`, TTL `CACHE_METADATA_TTL_S`.
2. A process-wide introspect TTL cache, TTL from `get_settings().db_schema_cache_ttl_s`, not from the `Settings` passed into the call.

Effects:

- `CACHE_BACKEND=none` still caches catalog lookups inside `introspect`.
- `Container(settings=...)` can point at one DSN while the TTL still comes from process-wide settings.
- `DB_SCHEMA_CACHE_TTL_S` and `CACHE_METADATA_TTL_S` can disagree.

**Fix**

Keep one cache owner. Prefer the service `ResponseCache`. If introspect keeps a TTL cache, take TTL and settings from the caller, and include them in the cache key.

---

## A5 — Medium: layering leaks

Documented rule: tools import `core.app` and `core.container`; guardrails are pure; clients do I/O; services own validation, redaction, and error translation.

| Location | Leak |
|---|---|
| `tools/database/db_run_query.py`, `db_explain_query.py` | Import `MAX_SQL_CHARS` from `integrations.database.constants` |
| `tools/newrelic/nr_run_nrql_query.py` | Import `MAX_NRQL_CHARS` from New Relic constants |
| `tools/cloudwatch/cw_run_insights_query.py` | Import `MAX_INSIGHTS_QUERY_CHARS` from CloudWatch constants |
| `tools/tickets/ticket_search_issues.py` | Import `MAX_QUERY_CHARS` / `MAX_JQL_CHARS` from the ticket guardrail |
| `resources/logs.py` | Calls the `cw_list_log_groups` tool instead of `CloudWatchLogsService` |
| `integrations/cloudwatch/guardrail.py` | `poll_query_with_backoff` sleeps and polls; that is runtime, not validation |
| `integrations/newrelic/client.py`, Linear/Jira clients | Raise `ToolError`, check credentials, redact error text |
| `integrations/tickets/jira_client.py` | Builds JQL with `build_jira_jql` after the service already validated |
| `integrations/database/guardrail.py` | Logs, redacts, and owns `sqlalchemy_error_detail` |
| `service/ports.py` | Imports database and ticket integration models |

These are not all production bugs. They make the one-path-per-source rule harder to keep, so a new client or catalog can skip a control the service was supposed to own.

**Fix**

Move schema bounds onto the tool via settings or a core constant. Point `logs://groups` at the CloudWatch logs service. Move polling into the CloudWatch logs service (or a client helper). Let clients return raw transport errors; let the service translate them to `ToolError`. Build JQL in the ticket service or guardrail, then pass the finished string to the client.

---

## A6 — Medium: published tool limits ignore settings

**Where**

- `src/opsinsight/tools/database/db_run_query.py` — `limit` `le=500`
- `src/opsinsight/tools/database/db_sample_rows.py` — `limit` `le=500`
- `src/opsinsight/tools/newrelic/nr_run_nrql_query.py` — `limit` `le=2000`
- `src/opsinsight/core/config.py` — `db_max_rows` default 500, `nr_max_rows` default 500, both configurable with `ge=1` and no upper bound matching the schema

**What happens**

The JSON schema is the contract the client model sees. If `DB_MAX_ROWS` is raised above 500, the tool schema still rejects a limit the guardrail would accept. If `NR_MAX_ROWS` stays at 500, the schema still advertises 2000 and the guardrail clamps later.

**Fix**

Align published `Field` bounds with the same settings the service enforces, or document that the schema is a hard ceiling and settings may only tighten it.

---

## A7 — Medium: `resolve_store` skips `rows_from_result`

**Where**

- `src/opsinsight/core/limits.py` (`rows_from_result`, `unique_column_names`)
- `src/opsinsight/integrations/database/introspect.py` `resolve_store` (lines 496–498)

**What happens**

`run_query`, `sample_rows`, and identifier search build rows with `rows_from_result()`, which suffixes duplicate column names (`id`, `id_2`). `resolve_store` does `zip(cols, row)` with no uniquify. Two columns with the same name silently drop one value.

**Fix**

Build store-lookup rows with `rows_from_result()`, then redact and cap as on the other DB paths.

---

## A8 — Medium: tests moved; packaging and agent docs did not

**Where**

Code and pytest now use `src/opsinsight/tests/` (`pyproject.toml` `testpaths = ["src/opsinsight/tests"]`). These still describe the old layout:

| Document | Stale claim |
|---|---|
| `AGENTS.md` | "Tests live beside the code"; "There is no `tests/` folder" |
| `CLAUDE.md` | Same; pytest collects `*_test.py` under `src/` |
| `README.md` | Test files sit next to the module; integration test path under `service/` |
| `docs/code-structure.md` | "no `tests/` folder"; `testpaths = ["src"]` |
| `pyproject.toml` hatch comment | "Tests live beside the code" |
| `.cursor/skills/pr-review/SKILL.md` and `.claude/skills/pr-review/SKILL.md` | Tests sit beside their module |

Hatch wheel exclude is still `**/*_test.py` and `**/conftest.py`. After the move, `src/opsinsight/tests/__init__.py` and the mirrored package tree can ship inside `opsinsight`.

`docs/plan/restructure-tests-to-tests-folder.md` is still marked awaiting approval, including the doc updates that were never done.

**Fix**

Exclude `**/tests/**` from the wheel and sdist. Point agent docs, README, code-structure, and the PR-review skill at `src/opsinsight/tests/`. Mark the restructure plan done or update its status.

---

## A9 — Medium: design and security docs are stale

**`docs/design.md`**

| Location | Stale statement | Current code |
|---|---|---|
| §3.3 | Tools import "the three source packages" | `tools/__init__.py` also imports `tickets` and `trace` |
| §3.3 | Container lists DB / CloudWatch / New Relic / Trace | `ticket_service` is also on `Container` |
| §5 | "There is no server-side `investigation_start` / `trace_request` step" | `trace_request` is implemented (§4.3a of the same doc) |
| §8 | Error types omit `TicketGuardrailError` | `core/errors.py` has it |
| §10 Phase 3 | Convenience trace is "CloudWatch-only" | Cross-source `trace_request` exists (Phase 5a) |
| §10 Phase 4 | "no OAuth/bearer; bind is open HTTP" | `MCP_AUTH_TOKEN` bearer auth is implemented |
| Appendix A | Package map omits `tests/`, `response_cache.py`, `doctor.py`, prompts | Those exist |

**`docs/security-audit.md`**

Still says 16 tools and old test paths (`tests/unit/test_audit.py`). `EXPECTED_TOOLS` in `src/opsinsight/tests/core/audit_test.py` lists 20 tools.

**Fix**

Treat `docs/design.md` as the as-built source of truth and update the rows above in the same change that next touches architecture docs. Refresh the security-audit inventory to 20 tools and the current test paths.

---

## A10 — Low: remaining redaction gaps

**Explain plans.** `DatabaseService.explain_query` returns the JSON plan with no redaction. Filter constants from the SQL can appear in the plan.

**Column defaults.** `describe_table` returns `Column.default` as text, unredacted, and the service caches that response.

**Non-dict NRQL rows.** `NewRelicService.run_nrql_query` redacts only when `rows[0]` is a dict.

**Fix**

Redact explain-plan text and column defaults with `redact_text` / `redact_row` before return. Redact every NRQL row that is a mapping; reject or stringify non-mapping rows instead of skipping the list.

---

## A11 — Accepted: shared bearer token, no per-tool scopes

HTTP access is one shared `MCP_AUTH_TOKEN`. Every authenticated client can call every tool and read every resource. There are no per-user identities or tenant scopes. This is accepted risk R1 in `docs/security-audit.md`. The real authorization boundary remains the DB role, IAM policy, and New Relic / ticket credentials.

No code change is required unless the deployment model changes to a shared multi-user server. That work is listed as not implemented in `docs/design.md` §7.1.

---

## A12 — Low: replica lag is absent from query metadata

`docs/design.md` §11 still lists replica lag as a risk with no metadata. `db_search_by_identifier` warns when matches exist only in historical/migration schemas. `db_run_query` does not report lag, so a missing row can be read as "the record does not exist" on a lagging replica.

**Fix**

If the replica exposes lag (`pg_last_xact_replay_timestamp` or equivalent), add it to `db_run_query` `meta`. Until then, keep the risk documented and tell the client model that a miss can be lag.

---

## Out of scope for this list

These are known and already tracked elsewhere; they are not new architecture defects:

- `investigation_start` is not implemented (`docs/design.md` §4.5).
- Ticket status change is not implemented (`docs/plan/ticket-systems-linear-jira.md`).
- Per-tool metrics, a tamper-evident audit sink, and dashboards are not implemented (`docs/design.md` §9).

---

## How to close an issue

1. Change the code on the layer that owns the control.
2. Add a test that fails without the fix.
3. Update this file: set Status to **Closed**, with the commit or PR.
4. If the change alters a convention, update `AGENTS.md`, `CLAUDE.md`, `docs/code-structure.md`, and `docs/design.md` in the same PR.
