# Fix Plan: Architecture Issues A1–A12

**Date:** 17 December 2026
**Source:** [`../architecture-issues.md`](../architecture-issues.md)
**Status:** Awaiting approval (documentation only; no code has been changed)
**Scope:** Close the open findings without changing behaviour outside the controls listed here.

## 1. Goals and non-goals

**Goals**

- Close A1–A10 and A12 with a code or doc change on the layer that owns the control, plus a test that fails without it.
- Keep the layering rule: `tools/*` → `service/*` → `integrations/<source>/guardrail.py` → `client.py`/`engine.py`.
- Keep the error shape `{"ok": False, "error": {...}}` and the rule strings that clients already see.

**Non-goals**

- A11 (shared bearer token, no per-tool scopes) stays an accepted risk.
- `investigation_start`, ticket status change, per-tool metrics, and a tamper-evident audit sink stay out of scope.
- No replica-lag query (A12 is docs only).

## 2. Decisions already made

| Topic | Decision |
|---|---|
| Plan location | `docs/plan/architecture-issues-fix-plan.md`, matching the existing `docs/plan/*.md` files |
| A6 limits | The tool schema is the hard ceiling. Settings may only tighten it. The New Relic `limit` bound drops from `le=2000` to `le=500`. |
| A12 replica lag | Docs and tool docstring only. No new query and no new `meta` field. |

## 3. PR breakdown

Order follows the findings file: High first, then the Medium items that depend on each other.

### PR 1: High-severity safety gaps (A1, A2, A10)

**A1: `db_describe_table` skips `BLOCKED_TABLES`**

- Call `check_table_allowed(name)` at the top of `introspect.describe_table`, the same way `sample_rows` does.
- Update the `db_describe_table` docstring to name the `blocked_table` refusal.
- Tests: `pg_shadow` and `pg_stat_activity` return `blocked_table` through the tool and through the `schema://db/table/{name}` resource.

**A2: redact in the service, not only in the catalog**

- In `DatabaseService.sample_rows`, `search_by_identifier`, and `resolve_store`: call `redact_rows` on what the catalog returns, then `_cap_rows`. This is the order `run_query` already uses.
- Keep the `redact_rows` calls inside `introspect` as defense in depth.
- Test: inject a fake catalog that returns an email address and assert that the service masks it, for all three methods.

**A10: remaining redaction gaps**

- `DatabaseService.explain_query`: redact the plan text before returning it.
- `describe_table`: redact `Column.default` before the response is cached.
- `NewRelicService.run_nrql_query`: redact every mapping row, not only when `rows[0]` is a dict. Non-mapping rows are stringified and redacted, or rejected.
- Tests: a plan with an email constant, a column default with an email, and an NRQL result whose first row is not a dict.

### PR 2: Catalog seam, one cache, row building (A3, A4, A7)

**A3: catalog ignores `engine_factory`**

- Catalog functions take an `engine` (or the engine factory) from `DatabaseService` instead of calling `get_engine(settings)` themselves.
- Service unit tests inject fakes through the constructor and stop calling `monkeypatch.setattr(introspect, ...)`.

**A4: two schema caches**

- The service `ResponseCache` becomes the single owner of catalog caching.
- Remove the process-wide `ttl_cache` in `introspect` (the fallback is to keep it but take the TTL and settings from the caller and include both in the cache key).
- `DB_SCHEMA_CACHE_TTL_S` is deprecated in favour of `CACHE_METADATA_TTL_S`. Record this in `.env.example` and the changelog.
- Test: with `CACHE_BACKEND=none`, two catalog calls both reach the engine.

**A7: `resolve_store` skips `rows_from_result`**

- Build store-lookup rows with `rows_from_result()`, then redact and cap as on the other DB paths.
- Test: a query that returns two columns named `id` yields `id` and `id_2`.

### PR 3: Packaging and docs drift (A8, A9, A12)

**A8: tests moved, packaging and agent docs did not**

- Add `**/tests/**` to the hatch wheel and sdist excludes in `pyproject.toml`. Fix the "Tests live beside the code" comment.
- Update `AGENTS.md`, `CLAUDE.md`, `README.md`, `docs/code-structure.md`, and both copies of the `pr-review` skill (`.cursor/skills/` and `.claude/skills/`) to describe `src/opsinsight/tests/` and `testpaths = ["src/opsinsight/tests"]`.
- Mark `docs/plan/restructure-tests-to-tests-folder.md` as done.

**A9: stale design and security docs**

- Fix every row in the A9 table of the findings file in `docs/design.md`: §3.3 (tickets and trace packages, `ticket_service`), §5 (`trace_request` exists), §8 (`TicketGuardrailError`), §10 Phase 3 and Phase 4, Appendix A.
- `docs/security-audit.md`: 20 tools and the `src/opsinsight/tests/...` paths.

**A12: replica lag (docs only)**

- Add a note to `docs/design.md` §11.
- Add one line to the `db_run_query` docstring: a missing row can be replica lag, not proof the record does not exist.

### PR 4: Layering leaks and published limits (A5, A6)

**A5: layering leaks**

| Leak | Fix |
|---|---|
| Tools import `MAX_SQL_CHARS`, `MAX_NRQL_CHARS`, `MAX_INSIGHTS_QUERY_CHARS`, `MAX_QUERY_CHARS`, `MAX_JQL_CHARS` from integrations | Move the bounds to `core/limits.py` and import them from there |
| `resources/logs.py` calls the `cw_list_log_groups` tool | Call `CloudWatchLogsService` through the container |
| `poll_query_with_backoff` in the CloudWatch guardrail | Move to the CloudWatch logs service (or a client helper) |
| Clients raise `ToolError` and redact error text | Clients raise raw transport errors; services translate and redact |
| `jira_client.py` builds JQL | Build JQL in the ticket service or guardrail; the client receives the finished string |
| `sqlalchemy_error_detail` in the database guardrail | Move to `DatabaseService` |
| `service/ports.py` imports integration models | Use neutral models in `core/` |

**A6: published limits**

- Keep static `Field(le=...)` bounds as the ceiling: 500 for `db_run_query` and `db_sample_rows`, and 500 for `nr_run_nrql_query`.
- Add `Settings` validators so `db_max_rows` and `nr_max_rows` cannot exceed those ceilings.
- Test: a config above the ceiling fails at startup with a clear message.

## 4. Per-issue table

| ID | Main files | Owning layer | New test | PR |
|---|---|---|---|---|
| A1 | `integrations/database/introspect.py`, `tools/database/db_describe_table.py` | guardrail / catalog | blocked-table describe test | 1 |
| A2 | `service/database_service.py` | service | fake-catalog redaction test | 1 |
| A10 | `service/database_service.py`, `service/newrelic_service.py`, `introspect.py` | service | explain, default, non-dict NRQL tests | 1 |
| A3 | `service/database_service.py`, `introspect.py` | service / catalog | service tests without module patching | 2 |
| A4 | `introspect.py`, `core/config.py`, `.env.example` | service | `CACHE_BACKEND=none` test | 2 |
| A7 | `introspect.py`, `core/limits.py` | catalog | duplicate-column test | 2 |
| A8 | `pyproject.toml`, agent docs, skills | packaging | wheel listing check | 3 |
| A9 | `docs/design.md`, `docs/security-audit.md` | docs | none (review) | 3 |
| A12 | `docs/design.md`, `db_run_query` docstring | docs | none (review) | 3 |
| A5 | tools, resources, clients, services, `ports.py` | all | existing error-shape tests, pinned | 4 |
| A6 | `core/config.py`, three tool files | tool / config | config validator test | 4 |

## 5. Risks

- Removing the introspect cache can mean more catalog queries. The service `ResponseCache` covers the common case; check cache hit rates after PR 2.
- Moving error translation (A5) can change `rule` strings. Pin the current strings in tests before moving anything.
- Configs with `DB_MAX_ROWS` or `NR_MAX_ROWS` above 500 will fail at startup after PR 4. Add a changelog note.
- `DB_SCHEMA_CACHE_TTL_S` is deprecated in PR 2. Keep it accepted but ignored for one release.

## 6. Verification (every PR)

```powershell
uv run pytest -m "not integration"
uv run ruff check .
```

- PR 1 and PR 2 also run `uv run pytest -m integration` against a reachable Postgres.
- PR 3 runs `uv build` and lists the wheel to confirm no `tests/` folder ships.
- `src/opsinsight/tests/core/audit_test.py` (tool inventory) must stay unchanged unless a tool is added.

## 7. Closing each issue

1. Change the code on the layer that owns the control.
2. Add a test that fails without the fix.
3. Set the issue's Status in `docs/architecture-issues.md` to **Closed** with the PR link.
4. If a convention changed, update `AGENTS.md`, `CLAUDE.md`, `docs/code-structure.md`, and `docs/design.md` in the same PR.
