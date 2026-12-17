# Plan: Fix FastMCP Review Findings (Redaction ReDoS, SQL Guardrail Gaps, CloudWatch Stop)

**Status:** ⏳ Awaiting Approval  
**Author:** AI Agent  
**Date:** 2026-12-14  
**Branch:** `fix/redaction-redos-and-sql-guardrail-gaps` (not created yet; will be cut from up-to-date `main`)  
**Source:** `/fastmcp-review` of `main` at `af70f49`

---

## 1. Goal

Fix the security and availability findings from the FastMCP backend review, one small
change per finding, each with a test that fails without the fix. Nothing is implemented
until this plan is approved.

## 2. Scope

The review offered the findings below. You ticked **F1** and **F2** and the public-contract
change. The free-text answer ("all, create the plan first") is read as "plan everything".
Strike any row you do not want.

| ID | Severity | In scope? | Selected by you |
|---|---|---|---|
| F1 | HIGH | Yes | Ticked |
| F2 | HIGH | Yes | Ticked |
| F3 | MEDIUM | Yes (confirm) | Via "all" |
| F4 | MEDIUM | Yes (confirm) | Via "all" |
| F5 | LOW | Yes (confirm) | Via "all" |
| F7 | LOW | Yes (confirm, see open question 1) | Via "all" |
| Contract | n/a | Yes | Ticked "yes" |

Out of scope: F6 (resolved by F1), F8, F9, F10 (informational), new dependencies,
CI changes, and any ticket write tool.

## 3. Findings and fixes

### F1 (HIGH): ReDoS in `_SECRET_KEY_RE`

- **Where:** `src/opsinsight/core/redaction.py`, `_SECRET_KEY_RE`.
- **Root cause:** the prefix `\b[\w.-]*(?:password|token|...)` is unbounded, so the regex
  engine retries it from many start positions on long runs of `[\w.-]` characters.
- **Measured (`redact_text`):** 40,000 × `a` takes 1.8 s; 39 KB of `ab-ab-…` takes 58 s.
  Redaction runs before truncation (by design), synchronously in the event loop, so one
  hostile log line or DB cell stalls every request.
- **Fix:** bound the prefix to `[\w.-]{0,64}`. Keep the `sep` and `value` groups unchanged.
- **Side effects:** a key name longer than 64 characters before the keyword is no longer
  matched as a whole; the keyword and value are still masked.
- **Test (red before fix):** in `tests/core/redaction_test.py`, `redact_text("ab-" * 13000)`
  and `redact_text("a" * 40000)` finish under 1 s. Also assert `db_password=x`,
  `"api_key": "x"` and `Authorization: Bearer <token>` are still masked.

### F2 (HIGH): `table_to_xml*` bypasses column redaction

- **Where:** `src/opsinsight/integrations/database/constants.py`.
- **Root cause:** `table_to_xml`, `table_to_xmlschema` and `table_to_xml_and_xmlschema` are not
  in the dangerous-function denylist. `SELECT table_to_xml('users', true, false, '')` returns
  a whole table as one XML cell; redaction keys on column names, so `<password_hash>` and
  `<api_token>` content comes back unmasked.
- **Fix:** add the `table_to_xml` prefix to `DANGEROUS_FUNCTION_PREFIXES`.
- **Side effects:** none for normal use.
- **Test:** in `tests/integrations/database/guardrail_test.py`, all three forms are denied;
  `xmlelement(...)` and ordinary `to_*` functions are still allowed.

### F3 (MEDIUM): function forms of blocked catalogs, and `ts_stat`

- **Where:** `integrations/database/guardrail.py`, `constants.py`.
- **Root cause:** `BLOCKED_TABLES` is matched only against `exp.Table` nodes. These pass:
  `pg_stat_get_activity(NULL)`, `pg_stat_statements(true)`, `pg_hba_file_rules()`,
  `pg_show_all_file_settings()`, and `ts_stat('<sql>')` (runs an inner query the column
  rules never see).
- **Fix:** deny `ts_stat`, the `pg_stat_get_` prefix, `pg_stat_statements*`,
  `pg_show_all_file_settings`, and match `BLOCKED_TABLES` names against function-call nodes.
- **Side effects:** queries calling these functions are rejected; this is the intent.
- **Test:** each function form is denied with a self-correcting `detail`; a user function
  that only contains one of these words is still allowed.

### F4 (MEDIUM): unbounded `fetchall()` before the response cap

- **Where:** `src/opsinsight/service/database_service.py`, `core/limits.py`.
- **Root cause:** the full result is buffered before cell truncation and the byte budget.
  `SELECT repeat('x', 200000000) FROM generate_series(1, 500)` passes the guardrail.
  Not exercised against a live DB (none reachable); the scenario follows from the code.
- **Fix:** read with `fetchmany` and a running byte budget, stop early, then redact, then cap,
  and set `meta.truncated`. Redaction stays before capping.
- **Side effects:** very large results are cut off earlier; `meta.truncated` already exists.
- **Test:** a fake engine that yields huge rows stops after the budget and `fetchall` is
  never called.

### F5 (LOW): CloudWatch query not stopped on a boto error

- **Where:** `src/opsinsight/service/cloudwatch_logs_service.py` (~lines 441-443).
- **Root cause:** `except (BotoCoreError, ClientError)` returns `_aws_error_response(e)` without
  calling `stop_query`, so a started query can keep scanning with no ceiling.
- **Fix:** best-effort `stop_query` in that path, reusing the timeout-path helper. A failure
  while stopping must not mask the original error.
- **Test:** a fake client whose poll raises `ClientError` records exactly one `stop_query`
  call and the response still carries the original error.

### F7 (LOW): more catalogs in `BLOCKED_TABLES`

- **Where:** `integrations/database/constants.py`.
- **Change:** add `pg_stat_replication`, `pg_subscription`, `pg_largeobject`, and (open
  question 1) `pg_settings`.
- **Test:** table-form queries are denied.

### Contract changes (separate explicit yes, given)

- Add `annotations={"readOnlyHint": True}` to all 20 `@mcp.tool()` decorators (tool files stay
  one-liners; this is decorator metadata only).
- Add `Field` bounds to unbounded inputs (e.g. `limit`, hour windows, string lengths), using
  the limits the guardrails already enforce.
- **Side effects:** the published JSON schema changes. A client sending an out-of-range value
  gets a validation error instead of a silent clamp.
- **Test:** `tests/core/audit_test.py` asserts every registered tool has `readOnlyHint`; a
  schema test pins the bounds.

## 4. Files expected to change

- `src/opsinsight/core/redaction.py`
- `src/opsinsight/integrations/database/constants.py`
- `src/opsinsight/integrations/database/guardrail.py`
- `src/opsinsight/service/database_service.py`, `src/opsinsight/core/limits.py`
- `src/opsinsight/service/cloudwatch_logs_service.py`
- `src/opsinsight/tools/**` (decorator annotations and parameter bounds)
- Tests under `src/opsinsight/tests/` beside each area above
- `CHANGELOG.md`, `docs/tool-reference.md`, `docs/security-audit.md`

## 5. Order of work

1. F1, 2. F2, 3. F3, 4. F4, 5. F5, 6. F7, 7. contract changes, 8. docs.
Each step gets its test written first and confirmed red, then the fix.

## 6. Validation

| Check | Command | Expectation |
|---|---|---|
| Lint | `uv run --no-sync ruff check .` | clean |
| Unit + coverage | `uv run --no-sync pytest -m "not integration" -q --cov=opsinsight --cov-report=term` | all pass, coverage ≥ 85% |
| Integration | `uv run --no-sync pytest -m integration -q` | reported "not run" (Postgres unreachable here) |
| Diff review | `git diff main...HEAD` | read in full before Approval 1 |

`uv run` fails locally ("failed to remove ruff.exe"), hence `--no-sync`. A local redis test
fails because the `redis` package is missing from the venv; that is environmental.

## 7. Process gates

- Work only on the branch above, never on `main`.
- **Approval 1** (commit) and **Approval 2** (merge) are asked separately; each covers only
  its own step.
- Stage files by explicit path; no `git add .`, no force-push, no stash or reset.
- Nothing is pushed unless you ask. Merge is local with `git merge --no-ff`.
- No new dependencies. Tests are never skipped, deleted or loosened to get green.

## 8. Open questions

1. Is `pg_settings` in or out of F7? The model may legitimately read non-secret settings.
2. Should the `Field` bounds cover only `limit` and time-window parameters, or every string
   input as well?
3. Confirm the scope in section 2 (F1 and F2 only, or all rows).

## 9. Approval status

- Plan approved: **pending**
- Approval 1 (commit): **pending**
- Approval 2 (merge): **pending**
