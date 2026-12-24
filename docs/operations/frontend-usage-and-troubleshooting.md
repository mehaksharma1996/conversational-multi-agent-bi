# Frontend usage, limits, and troubleshooting

Applies to the React client in `apps/web/`. Design of the reload behavior is in
[workspace recovery](../architecture/workspace-recovery.md); a guided tour is in the
[demo walkthrough](demo-walkthrough.md).

## Preparing tabular data

Open **Data** to see the file formats, upload-size limit, and row limit reported by the running API.
The browser rejects an obviously unsupported extension or oversized file before sending it, but the
API remains authoritative. Excel uploads add a sheet-selection step; CSV uploads proceed directly to
profiling.

The schema review summarizes rows, columns, missing cells, duplicate rows, and type warnings. Its
column profile shows stored and inferred types, completeness, uniqueness, and sample values. Mapping
suggestions include their reason and confidence; low-confidence suggestions stay unselected. Confirm
only mappings supported by the profile. The explicit ready screen appears after the API accepts the
mapping, and **Open analysis** advances to deterministic analysis.

During upload or profiling, **Stop waiting and check** cancels only the browser's wait. It does not
claim to stop server work. The client checks the workspace state and reports whether the change
finished, failed, or remains uncertain; it does not automatically repeat a possibly completed upload.

## How an answer is presented

| Part | Source | What it means |
|---|---|---|
| Headline, observations, limits | Computed by code from the query rows (`src/agents/sql_insights.py`) | Values keep the query's precision; no currency or unit is guessed; causal wording is disclaimed. The API does not return cell-level references, so check them against the table. |
| Generated SQL | The model's draft, after validation | Always visible. Not proof it answers the intended question. |
| Result table | The executed rows | First 25 rows shown; *Show all* reveals up to the server's 500-row cap. |
| Sources | Retrieved passages | File, page, relevance, and the first 240 characters (personal data redacted). "Source N" in an answer links to its passage. |
| What was checked | `provenance.evidence_statuses`, `policy_sql_status` | Structural checks on references, quotations, and literal policy values. `Reference verified` is not semantic truth; `Meaning not evaluated` is shown when meaning was not assessed. |
| How this was produced | `provenance.execution` and answer status | Ordered workflow stages derived from recorded counts. No timestamps, prompts, or model output exist behind it. |

## Approval states

`Awaiting approval` (nothing has run) → `Approve SQL` / `Edit SQL` + `Run edited SQL` / `Reject SQL`.
A rejection, a refused edit, or a restart ends as `Not executed` with no result table. A policy-linked
query whose edit no longer applies the extracted policy conditions falls back to the document answer. If
no condition was extracted, the policy check reads "not evaluated" and does not stop the query.

## Known limitations

- Pending approvals live in API process memory and are cancelled safely on restart.
- The interface restores one workspace per page load; there is no workspace picker.
- Older answers lose their rows once more than `MAX_CHAT_DATAFRAMES_RETAINED` newer ones exist.
- Accessibility is checked with axe, keyboard journeys, and responsive checks in Chromium only. No
  manual screen-reader test and no formal WCAG audit has been done, and Plotly's SVG is excluded
  from axe. Nothing here claims WCAG conformance.
- Browser verification ran in Chromium on Windows. Firefox, WebKit, and real devices are untested.
- The scripted-model journeys do not measure real-model accuracy.
- Windows only (SEC-2 follow-up usability defect): if another process (MCP, a backup or
  antivirus tool) holds a workspace's document index open when its documents are deleted, the
  retired index file cannot be removed. Uploading PDFs to that workspace then fails closed with
  "The workspace's document index cannot be written" until the file is removed. Nothing is
  exposed: the retired index answers no retrieval. On Linux, including the supported production
  containers, the file is removed at deletion and the behaviour does not occur.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| "Restoring or starting workspace…" for several seconds after an API restart | The first request rebuilds the table, analysis, and document index. Wait; it ends with "Your workspace was restored." |
| "Your earlier workspace is no longer available." | It expired (default 24 h of inactivity), was deleted, or the API runs without `DURABLE_METADATA=true` and restarted. A new workspace was created; re-upload. |
| Error with *Retry workspace* on load | The API was unreachable or unhealthy. Check `/health/ready`, then retry. No new workspace is created while this error shows. |
| "These documents were indexed by a retired search backend. Upload the PDFs again to search them." | The workspace's documents were indexed before the SQLite document index became the default (SEC-2 S4). The workspace, its data and its history are kept; document questions are refused until the PDFs are uploaded again on the Documents stage. |
| "The workspace's document index cannot be written" on a document upload (Windows, after a document deletion) | Another process held the retired index open during the deletion, so its file was kept (see Known limitations). Close the process holding the file, then delete the workspace (export anything you need first) and upload again in a new workspace; workspace deletion removes the directory once nothing holds it open. Retention expiry also removes it. Waiting or retrying the upload alone does not help. |
| "The search index for these documents cannot be used." | The workspace's document index is missing, damaged, or encrypted with a different `APP_ENCRYPTION_KEY`. Remove the indexed documents and upload the PDFs again; the file is never rebuilt or overwritten in place. |
| Sample questions are greyed out | The demo table must be confirmed (schema step) and, for model-backed questions, the data-sharing notice accepted. Policy and hybrid questions also need the policy PDF. |
| "Could not reach the server" / "took too long" | Network failure or the 120 s client timeout. Your question is put back in the box; send it again. |
| A data upload says its outcome is unconfirmed | The connection ended after the request began, so the server may still have finished. Use **Check server state**; do not upload again until reconciliation completes. |
| A selected file is rejected before upload | Its extension or size conflicts with the limits shown by the API. Choose a listed CSV/Excel format within the displayed size; server validation may still reject malformed content or excess rows. |
| A pending approval became "Not executed" | The API restarted (or an edit was refused). Ask again. |
| `Load demo data` says the files could not be loaded | The static server did not serve `/demo/*`. Rebuild the web bundle (`apps/web/public/demo` is copied into it). |
| Real-stack run fails to start | Ensure `.venv` exists, port 8010 and 4180 are free, and `npm run build` succeeded. Logs: `work/e2e-stack/api.log`, `web.log`. |

## Running the browser tests

```powershell
cd apps/web
npm run test:e2e        # mocked API journeys + axe baselines (the Docker-only specs skip)
npm run test:e2e:real   # real API with a scripted model (no Docker); builds the bundle first
```

The real-stack run also includes the UI-6b investigation journeys
(`e2e/real/investigation-journey.spec.ts`). They restart the API with the test-only factories in
`tests/e2e/investigation_app.py`: investigation routing enabled, with scripted bounded adapters or,
for the production-configuration journey, none. These factories use their own data directories
under `work/e2e-stack/`. They prove wiring only; production investigation execution stays
unavailable until PROD-1 (#198).

`E2E_CAPTURE=1` additionally refreshes `docs/assets/demo/*.png`. The Docker-based real-stack specs
(`E2E_REAL_STACK=local|fake`) still require Compose and were not run for this change.
