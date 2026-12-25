# Incident and debugging guide

Scope: the local FastAPI + React deployment. No hosted telemetry stack is bundled, so diagnosis uses the
process log, the audit files, the evaluation suite, and an operator-provided OTLP backend when trace export
is enabled. See
[audit-and-observability.md](../governance/audit-and-observability.md) for what each records.

## 1. Start from the request ID

Every error in the web UI shows "Request ID: ..." and every assistant answer shows one too. The same value is the
`X-Request-ID` response header. Ask the user for it; do not ask them to paste questions, SQL, or documents.

Find it in the API process output (telemetry is one JSON object per line, on stderr by default):

```powershell
# If you captured the API output to a file:
Select-String -Path api.log -Pattern '"request_id": "<the id>"'
```

You will typically see an `http.request` line (route template, status, duration, `error_code`) and, for questions, an `agent.answer` line
(route, outcome, `error_category`, retrieval and SQL counts). For a server error you will also see `api.unhandled_error`; the Python
traceback is in the same process log under the same ID (`api_request_failed request_id=...`). Tracebacks can name files and library internals;
treat the process log as sensitive.

Audit records for the same request:

```powershell
Get-Content data\audit\<tenant-id>.jsonl | Select-String '"request_id": "<the id>"'
```

Tenant IDs are opaque hashes of the identity; in local development mode there is one fixed tenant.

If `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` is configured, query the trace backend for
`bi.request_id = "<the id>"`. The API root and its sanitized request, orchestration, model, storage, audit,
and background-job spans share a trace. Absence of a trace is not an application failure: export is optional
and exporter failures never change request or job outcomes. Check collector reachability and the API process
log; do not add URL credentials or enable automatic content-capturing instrumentation as a workaround.

To see *which model step* was slow, failing, or expensive, filter the same request ID for `llm.call` lines: each one has the step
(`llm_purpose`), `duration_ms`, token counts when the provider reports them, `llm_retries`, and `outcome`. `agent.answer` carries the totals
(`llm_calls`, `llm_duration_ms`, `llm_prompt_tokens`, `llm_output_tokens`, `llm_estimated_cost_microusd`). Many `route` or `sql_correction` calls
for one question suggest repeated structured-output repairs or SQL retries; high `llm_retries` points at provider throttling.

## 2. Read the error category

| `error_category` / `error_code` | Meaning | First checks |
|---|---|---|
| `unsafe_query` | The guard refused the model's SQL (blocked keyword, table/column/function not allowed, not a single SELECT) | Expected behavior. Ask whether the question requested a change; try rephrasing. Repeated refusals for normal questions suggest a prompt/model regression: run the evaluation suite. |
| `sql_generation` | The model returned nothing usable, or SQL failed after one correction | Rephrase; check the schema mapping and column names |
| `timeout` | Query exceeded the 5-second deadline | Narrow the question; large tables |
| `retrieval_or_grounding` | No document chunk was relevant enough, so the model was not called | Check `retrieval_candidates` vs `retrieval_rejected_distance`; verify the right PDFs are indexed; consider `RETRIEVAL_MAX_DISTANCE` |
| `provider_failure` / `provider_configuration` | Gemini call failed, or Gemini is unavailable (no key or `LOCAL_ONLY_MODE`) | Check key, quota, network, local-only setting |
| `invalid_input` | Bad upload or request (also HTTP 4xx codes) | Check file type, size limits, sheet name |
| `not_found` | Resource missing, expired, belongs to another tenant, or the API was restarted without durable metadata | See "Workspace was not found" below before deleting any files |
| `conflict` | Consent not accepted, or schema not confirmed | Complete the missing step |
| `dependency` | Embedding model could not load or run | First PDF upload may download the model; check disk and network |
| `internal` | Unhandled error | Use the traceback in the process log |

## 3. Common situations

**"Workspace was not found" after it worked.** Do not delete anything under the storage root
(`data/api/` natively, `/data/api` in the API container) until you know which configuration you have. With
durable metadata on, those directories are the only copy of recoverable user data.

1. **Look for an ordinary cause.** A `workspace.expired` audit event with reason `retention_expired`
   means the sliding retention window (`SESSION_RETENTION_HOURS`) passed. `workspace.deleted` means
   someone deleted it. In both cases the files are already gone: start a new workspace and re-upload.
2. **Find out whether metadata is durable.** Read the latest `service.started` line in the process log
   (`docker compose logs api` under Compose):

   | Field | Meaning |
   |---|---|
   | `durable_metadata` | `true`: workspaces are meant to survive a restart. `false`: they are not |
   | `metadata_quarantined` | `true`: a metadata database that could not be read was moved aside, on this start or an earlier one, and is still there |
   | `workspaces_restored`, `workspaces_expired_on_start`, `uploads_dropped` | What this start recovered, expired, and dropped |
   | `sweep_enabled`, `orphans_swept` | Whether startup deletes directories no record owns, and how many it deleted |

   Compose sets `DURABLE_METADATA=true` and `SWEEP_ORPHANED_WORKSPACES=true`. Both are off by default
   outside Compose. A `.metadata/` folder in the storage root means durable metadata was on at some point,
   even if it is off now.
3. **Follow the matching case.**

   - **Durable, not quarantined.** A restart restores the workspace
     ([ADR 0022](../adr/0022-durable-workspace-metadata.md)), so a restart alone does not explain the
     error. The first request after a restart rebuilds the workspace and can be slow. Check that the caller
     is the same tenant (another tenant's workspace also returns "not found") and that the API is using the
     same data directory or volume. Delete nothing by hand. Startup sweeps true orphans when the sweep is on.
   - **Durable, quarantined.** The unreadable database was kept as
     `.metadata/metadata.db.corrupt-<UTC stamp>` and a new, empty one was created, so every existing
     workspace directory now looks orphaned. While that file is there, every start keeps those directories,
     reports `metadata_quarantined: true`, and logs a warning that begins "Workspace metadata could not be
     read". Builds before 2026-12-24 kept them for one start only: on those, do not restart the API.

     **Retention is paused for the kept directories.** They are not deleted when `SESSION_RETENTION_HOURS`
     passes, so uploaded data can stay on disk longer than your policy allows. The sweep of all other
     orphaned directories is paused too. Workspaces created since then still expire normally.

     An operator must do the following:

     1. Stop the API (`docker compose stop api`) and copy the whole storage root somewhere safe.
     2. **To recover the data,** restore a verified backup with `--replace`, as described in
        [backup and restore](local-containers.md#backup-and-restore-workspace-state). It moves the current
        storage root aside, including the `.corrupt-` file. Delete that copy, and your own from step 1, once
        you no longer need them: retention does not cover them.
     3. **To give up the data,** move every `metadata.db*.corrupt-*` file out of `.metadata/`. With
        `SWEEP_ORPHANED_WORKSPACES=true`, the next start **permanently deletes** the kept directories. With
        the sweep off, delete them yourself.
     4. Start the API and check that `metadata_quarantined` is `false`. Retention then applies again.
   - **Not durable, and no `.metadata/` folder.** Workspace records live only in API memory, so a restart
     loses every workspace. Start a new workspace and re-upload. Directories left from before the restart
     cannot be recovered by the application. With the API stopped, you can delete them.
   - **Not durable now, but `.metadata/` exists.** The setting was probably turned off after data was
     stored. The data may still be recoverable: stop the API, copy the storage root, and start with
     `DURABLE_METADATA=true`. Do not enable the sweep while durable metadata is off, because every existing
     directory then counts as an orphan and is deleted at startup.

**An answer carries a grounding warning or "uncited".** This is the detector working. Read the cited sources in the UI. The telemetry line shows `grounding_status`, `invalid_citation_count`,
`unverified_quote_count`. Do not use the answer without checking the evidence.

**A hybrid answer says it fell back to the document answer.** The generated SQL was refused or failed.
Check `policy_sql_status`: `mismatch` includes missing or unjustified predicates,
`conflicting_evidence` means the extracted sources disagree, and `unverified` means the SQL used an
unsupported expression shape. `not_evaluated` is not a refusal: no policy predicate survived extraction,
the query ran without a policy comparison, and the answer says so. `criteria_provenance` says whether criteria were traced or excerpt
fallback was used. The status and counts are safe to inspect; review SQL and excerpts only in the
authenticated product UI.

**Suspected cross-tenant access.** Treat as a security incident. Reproduce with `python -m scripts.run_evaluations` (the isolation cases are critical checks). Verify the audit chain for the affected tenant
(`JsonlAuditSink(...).verify(tenant_id)`); a `False` means the file was edited or truncated. Confirm no proxy is injecting identity: the API ignores client tenant headers by design.

**Audit gap.** Search the process log for `audit_write_failed` and the telemetry event `audit.write_failed`. Causes are usually a full disk or permissions on `data/audit/`. The operation itself was not rolled back.

## 4. Detecting a behavior regression

```powershell
& ".\.venv\Scripts\python.exe" -m scripts.run_evaluations --output evals/results/latest.json
```

A failing gate names the check and case. Prompt, retrieval-setting, or dataset drift is reported as "changed; review". See
[evaluation.md](../governance/evaluation.md#interpret-a-failure).

## 5. What not to do

- Do not set `DEBUG_LOG_RAW_CONTENT=true` on a shared machine or to investigate someone else's data; it writes raw questions and SQL to the log.
- Do not attach process logs, uploaded files, or audit files to public issues without reviewing them first. Audit and telemetry are content-free by design, but process logs contain tracebacks.
- Do not "fix" a refused query by loosening the SQL guard or the allowlists; fix the prompt or the question, and add an evaluation case.
- Do not edit audit files. If one must be repaired, keep the original and record why.

## 6. Escalation checklist

1. Request ID(s) and time.
2. `http.request` and `agent.answer` telemetry lines, and audit events for that ID (no user content).
3. Output of the evaluation run and `verify()` result if isolation or audit integrity is in doubt.
4. Version (git commit), `LOCAL_ONLY_MODE`, and whether Gemini is configured.
