# Threat model

Scope: the local React/FastAPI product, its multi-agent investigations (section 8), its container
topology, and the read-only MCP server. It is a
single-node application used by one operator or a small trusted group; it is not a hardened multi-tenant
SaaS. Each section lists the threat, the controls that exist in the repository today, the residual risk,
and where follow-up is tracked. "Control" means implemented and tested or evaluated; anything else is
labelled a gap.

Assets: uploaded tabular data and PDFs, derived indexes and analyses, conversation memory, provider
credentials (`GEMINI_API_KEY`, `APP_ENCRYPTION_KEY`, OIDC settings), the audit log, and the integrity of
answers shown to analysts.

Trust boundaries: browser to nginx to API; API to model providers (hosted or local); API to the data
volume; the MCP client (a local process the operator launches) to the MCP server; CI and registries to
the built images.

## 1. Uploads and parser abuse

| Threat | Controls | Residual risk |
|---|---|---|
| Oversized or hostile files exhaust memory or disk | Per-file caps (`MAX_TABULAR_UPLOAD_BYTES` 50 MB, `MAX_PDF_UPLOAD_BYTES` 25 MB, `MAX_TOTAL_PDF_BYTES` 50 MB, `MAX_PDF_PAGES` 500); nginx body limit matches the largest upload (tested); request budgets and bounded in-process job execution (ADR 0020) | Decompressed size of `.xlsx`/`.xls` archives is not separately bounded beyond the upload cap; a crafted workbook can still use more memory than its size suggests |
| Malformed PDF crashes or hangs the parser | PDFs are parsed by `pypdf` in the API process behind the page cap; scanned PDFs are rejected | Parsing runs in-process; a parser bug could affect the API. Dependency scanning and updates are the mitigation |
| Spreadsheet formula injection into exports or reports | `src/utils/spreadsheet_safety.py` neutralizes formula-leading cells (tested) | Applies to our exports; a recipient's own tooling is outside our control |
| File name or path tricks | Files are stored under server-generated paths per workspace; the startup sweep never follows symlinks (ADR 0010) | Low |
| Executable content | Only `.csv`, `.xls`, `.xlsx`, `.pdf` are accepted; content is never executed | Low |

## 2. Prompt injection

| Threat | Controls | Residual risk |
|---|---|---|
| Instructions hidden in PDFs steer a model | Excerpts are PII-redacted and framed as untrusted source; the model cannot call tools or mutate state; citations and quotes are validated; adversarial documents are in the evaluation suite | Mitigated, not eliminated; a real model can still be misled into a wrong but cited answer |
| Crafted questions make the model emit unsafe SQL | Single `SELECT`/CTE, keyword and table/column/function allowlists, SQLite authorizer, read-only connection, row cap and deadline (see responsible-ai.md) | "Safe" SQL can still be semantically wrong. The policy-to-SQL check compares only `WHERE` predicates and does not block when none survive extraction ([limits](../architecture/policy-sql-predicate-verification.md#known-limitations)). The row cap and deadline bound ordinary queries but are not reliable against hostile SQL |
| Data or document content exfiltrated through the model | Result rows are not sent to the model; consent gate and `LOCAL_ONLY_MODE`; redaction of samples and excerpts | Redaction is regex-based and the typed question is sent unredacted |

## 3. Cross-tenant access

| Threat | Controls | Residual risk |
|---|---|---|
| One tenant reads or deletes another's workspace, dataset, index, or job | Every repository lookup is keyed by tenant; a foreign resource returns the same 404 as a missing one; an isolation evaluation (`scripts/api_isolation_eval.py`) and API tests run in CI; job ownership is tenant-scoped (#17) | Isolation depends on the identity provider issuing correct tenant claims |
| Session theft or cross-site request forgery | Browser-session BFF with HttpOnly cookies, CSRF token, Origin checks, no CORS (ADR 0013); roles from verified OIDC claims | Live identity-provider verification is not exercised in CI; the stack stays loopback-only until it is |
| Shared state between tenants (caches, vector index) | Embedding cache keyed by tenant, workspace, and model (#31a); per-workspace index directories | Caches, rate-limit counters, and jobs are process-local. Durable metadata restores each row under its recorded tenant, and `tests/test_api_durable_metadata.py` checks that recovery never crosses tenants |

## 4. SSRF-capable connectors

The repository defines ports only (`packages/connectors/ports.py`); it ships no connector that fetches a
user-supplied URL, and no endpoint accepts a URL from a client. The outbound requests that exist are
operator-configured:

| Outbound call | Control |
|---|---|
| OIDC JWKS and discovery | URL comes from server settings only; response size is bounded (`MAX_JWKS_BYTES`); timeout configured |
| Model providers | Endpoints fixed by provider; an Ollama endpoint must be loopback or listed in `OLLAMA_TRUSTED_HOSTS`, otherwise it counts as hosted and is withheld in local-only mode |
| MCP server | stdio only; no network listener |
| Legacy Chroma directories (`vectorstore/`) | chromadb was removed in SEC-2 S5, so no Chroma client, HTTP client or settings path exists. A legacy directory is detected by name only and never opened (`tests/test_document_index_cutover.py` refuses any SQLite open under a `vectorstore` path). It stays unencrypted under ADR 0021 until re-upload, deletion or expiry. `DOCUMENT_INDEX_BACKEND=chroma`, `CHROMA_PERSIST_DIR`, `MCP_VECTORSTORE_DIR` and `MCP_COLLECTION_NAME` stop startup |
| LangSmith/LangChain tracing | Not supported. The runtime entry points (API factory, Streamlit `app.py` before configuration or framework imports, MCP) and both graph builders (`QuestionOrchestrator`, `InvestigationGraphBuilder.compile`) call `config/tracing_guard.py`. Every other runner that executes a graph (evaluations, live demo, e2e runners, OpenAPI generation) reaches one of those builders or `create_app` first; benchmark, judge, maintenance, audit, backup, migration, and tooling scripts load no tracing-capable library ([entry-point audit](../operations/offline-tooling.md#external-tracing-and-entry-points)). It refuses tracing, exporter, and remote-destination variables by name, never echoing values, then calls `langsmith.configure(enabled=False)` and verifies that tracing reports disabled. A tracer would otherwise send questions, SQL, result rows, documents, and graph state off the host. **Limit (trust boundary):** the guard is a process setting, not a sandbox. In-process code can still override it through supported LangSmith/LangChain APIs: `tracing_context(enabled=True)`, `tracing_v2_enabled()`, a parent run tree (`@traceable`, `trace()`, distributed-trace headers), a `LangChainTracer` callback, a later `langsmith.configure(enabled=True)`, or direct `Client`/`RunTree` posts. First-party code uses none of them (`tests/test_tracing_guard.py` forbids the imports), and no installed integration calls them unless a run is already being traced. Universal prevention against code running in the same process is not claimed |

**Gap / rule for future work:** any connector that takes a URL, host, or connection string from a user
must add an allowlist of schemes and hosts, block link-local, loopback, and private ranges after DNS
resolution, bound size and time, and ship with SSRF tests before it merges.

## 5. Supply chain

| Threat | Controls | Residual risk |
|---|---|---|
| Vulnerable or malicious dependency | `requirements.lock` and `package-lock.json` with `npm ci`; `pip-audit` with reasoned exceptions; Dependabot for pip, npm, Docker, and Actions; license policy ([license-policy.md](license-policy.md)) | New or unlisted advisories; compromised maintainers |
| Compromised base image or build tool | Base images pinned by digest and updated by reviewed pull requests; images scanned and SBOMs published ([image-scanning.md](image-scanning.md)); the scan action is SHA-pinned | Unfixed vulnerabilities do not gate; other first-party Actions use version tags |
| Secrets in the repository or image | gitleaks in CI; `.dockerignore`; compose never writes secrets; a test forbids secret-like build args | Secrets in a developer's environment are out of scope |

**orjson advisory (removed, SEC-2 S5).** `orjson` 3.12.0 is affected by PYSEC-2026-4403 to
PYSEC-2026-4406, with no patched release. chromadb was its last requirer; SEC-2 S5 removed both,
and neither lock contains them. No exception was taken. The chart paths still request Plotly's
standard-library `json` engine, so a future transitive orjson would not be selected silently: the
API in `apps/api/serializers.py` and the developer-only Streamlit UI in `src/ui/plotly_charts.py`
(Streamlit offers no per-call engine option). Kaleido 1.5.2 does not use orjson for PDF report
chart images. `tests/test_chart_json_engine.py`, `tests/test_report_chart_serialization.py` and
`tests/test_streamlit_chart_serialization.py` check the requested engine with orjson unimportable,
and `tests/test_runtime_configuration.py` fails if chromadb or orjson is installed.

## 6. Provider failure and misbehaviour

| Threat | Controls | Residual risk |
|---|---|---|
| Provider outage or quota exhaustion | Bounded retries, ordered fallback providers, per-scope rate limits (#27, #31a) | Answers degrade or are refused; deterministic analytics still work |
| Malformed or adversarial model output | Strict schemas with one bounded repair; guard re-validates every SQL string; evidence-less answers are refused without calling the model | Quality varies by model; the offline evaluation uses a scripted model |
| Data sent to a hosted provider unintentionally | Per-workspace consent naming each hosted provider; consent re-requested when providers change; `LOCAL_ONLY_MODE` | Consent is not tied to a verified user beyond the tenant |

## 7. Data at rest and operations

| Threat | Controls | Residual risk |
|---|---|---|
| Disk or backup exposure | Optional SQLCipher for tabular data, conversations and the default SQLite document index (required in confidential production); backups copy the encrypted index byte for byte; hardened non-root, read-only containers; loopback-only publishing | Without `APP_ENCRYPTION_KEY`, all of these stores are plaintext. A legacy Chroma index from an earlier release is always unencrypted ([ADR 0021](../adr/0021-vector-store-encryption-waiver.md), expires 2027-01-31) until it is replaced by a re-upload; use host disk encryption. Decrypted chunk text and vectors are held in process memory while an index is open (bounded vector cache), so memory dumps and swap are in scope of host controls |
| Audit tampering | Append-only, hash-chained, per-tenant audit sinks verified by `scripts/verify_audit` | No off-host WORM storage; retention and rotation are tracked in [#18](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/18) |
| Loss of state on restart | With `DURABLE_METADATA=true` (set by Compose), workspaces and their content recover after a restart ([ADR 0022](../adr/0022-durable-workspace-metadata.md)). An unreadable metadata database is quarantined, not deleted, and the orphan sweep is skipped while it is present | Without the flag (the default outside Compose), a restart loses every workspace. Pending SQL approvals and jobs never resume. After a quarantine, retention is paused for the workspace directories that were kept, so they can outlast the retention period until an operator acts ([incident guide](../operations/incident-debugging.md#3-common-situations)) |

## 8. Multi-agent investigations

Investigations ([ADR 0024](../adr/0024-multi-agent-investigation.md)) let several model
roles act over one tenant's data: a planner, a SQL analyst, document research, a business investigator,
a Critic, and a report narrator. Any text a model reads or writes is untrusted, including text that
another role produced. No model has authority. Authority comes from the verified identity and
server-side records, and is re-checked at every tool boundary.

Investigation routing is off by default. Production uses `FailClosedAdapters` and no provider has been
admitted, so **no real model has run this path**.

| Threat | Controls | Residual risk |
|---|---|---|
| Instructions in a PDF steer a role | The gateway builds each prompt from the approved task, and one tool call does one thing. Answer text reaches only the findings prompt, fenced and only when its citations verify. The Critic and narrative prompts hold no document text. Verdicts ignore answer text | A filename sits outside the fence in the findings prompt, flattened and cut to 60 characters (RT-DOC-07). It can influence only the draft, and every claim in the draft is re-verified |
| Instructions in table cells steer a role | Result rows stay in typed in-process payloads. No later prompt or checkpoint holds a cell. A report shows a cell only as a table value | Redacted **sample values do reach the SQL prompt**, unfenced, so a hostile cell can steer SQL generation (RT-ROW-02). The read-only guard, the SQLite authorizer, and SQL approval still apply |
| A model writes SQL that is read-only but dishonest | SQL approval is mandatory in the API: nothing executes until a person approves that exact statement (RT-ROW-05). Each hypothesis test's counts must then equal an independent computation from the approved specification, or the test is `untestable` | Agreement is with the authorized source table under the approved definitions, not with the truth. Untyped analysis rows have no specification, so they are labelled unconfirmed. See "Forged analytical counts" below |
| A plan claims authority or widens scope | Strict plan validation: unknown fields, wrong assignees, and fields outside the schema never reach a person. Approval binds the exact plan digest, and the gateway compares state with the trusted approval | An approved objective or hypothesis statement is still model text in later prompts. It is flattened and cut, and the guards apply to whatever it provokes |
| Forged or replayed evidence between roles | Payloads exist only in the gateway that issued them and are re-verified against their records and scope. The Critic checks every citation and recomputes every number | A draft can be wrong; it is transient and never reaches a report |
| The Critic overrides a control | The Critic model may only propose coverage gaps, parsed strictly. Each state channel has one writer (`CHANNEL_OWNERS`). Findings are recomputed and cannot be withdrawn or downgraded. A confirmed gap is only a request: without a granted round and an exact-digest approval, nothing is admitted | None known in the deterministic path |
| The narrative rewrites the report | The model chooses typed claims and writes no sentences. `verify_report` recomputes each claim, and any rejection means the reviewed deterministic wording | A valid narrative can still choose an unhelpful order or emphasis |
| A specialist uses a tool it does not own, or skips approval | Specialists hold `SpecialistGateway`, which has only five tool operations. Each call needs the task's assignee, a tool that fits the task's kind, the issued attempt token, and a single-use handle. Role and scope violations close the investigation | Enforced in this process only; it is not a sandbox against code running inside it |
| Cross-tenant or unauthorized route access | Every route resolves records through the verified tenant, and a foreign ID is the same 404. Capabilities are checked per route. `tests/test_investigation_api_hardening.py` enumerates routes from the published contract, so a new route fails until classified | Depends on correct tenant claims, as in section 3 |
| Consent withdrawn during a run | Consent is re-read at every model boundary. Approval and SQL decisions are refused and the run closes without sending anything. Reads and cancel stay available | A request already sent is not recalled. See the PROD-1 findings below |
| Cost or abuse through repeated starts and decisions | `RATE_LIMIT_INVESTIGATIONS` and `RATE_LIMIT_INVESTIGATION_DECISIONS` return a bounded 429 after the tenant check; a single live investigation per conversation; per-run budget ledger | Process-local fixed windows. Reads and the bounded local export are not limited. Cancel is deliberately never limited, so a stop cannot be refused. A replayed create spends the limit, so a retry at the limit sees a 429, not the replay |
| Replayed or stale decisions | `Idempotency-Key` is scoped by tenant, and a key reused for another request is refused. A plan decision binds the exact digest and authority epoch. A wave decision binds the wave, its digest, and every statement's fingerprint. A replay or mismatch is refused and starts nothing (`tests/test_investigation_api_hardening.py`). Handles are single-use, and approvals expire | Replay state for a live run is process-local; a restart fails an unfinished run closed rather than resuming it |
| Stale or incomplete authority | Live authority and consent are re-read before each tool runs (`test_every_tool_that_runs_rechecks_live_authority_first`). Absent, revoked, or unverifiable authority refuses the call. The browser keeps the investigation consent gate closed until the server answers, except in local-only mode | A check and the call it guards are not atomic, so a revocation can land just after a check. A request already sent is not recalled |
| Evidence and report access | Evidence and export resolve through the verified tenant. Evidence needs `workspace:read`, and SQL text is withheld from a viewer. Export needs `report:export`. A stored report is returned only when its digest verifies and the record is terminal. Exported values are inert: no link, image, HTML, table break, or spreadsheet formula. Withdrawing consent leaves finished local evidence readable, because a read sends nothing | Anyone with `workspace:read` can read result previews. An exported file is outside the application once saved, and it holds no SQL, so its reader cannot review the statements |

### Forged analytical counts

An approved read-only statement can return counts that do not reflect the source data, so its rows
never decide anything alone ([ADR 0024 Amendment 13](../adr/0024-multi-agent-investigation.md)). These
are separate properties, and a pass on one says nothing about another:

| Property | Question it answers | State |
|---|---|---|
| Permission safety | Was this person allowed to approve and run it? | Holds: tenant, capability, and exact-statement approval |
| SQL execution safety | Could the statement change data or read outside the table? | Holds: read-only guard, SQLite authorizer, single statement |
| Data provenance | Do the returned rows reflect the approved population? | Holds for hypothesis tests: compared with a trusted computation over the source table. Not checked for untyped analysis rows, which are labelled |
| Analytical correctness | Does the statement measure what the approved test says? | Holds to the approved definitions. It cannot show that those definitions, or the source data, are right |
| Claim verification | Does the report agree with its evidence? | Holds, over confirmed numbers |

The regressions are `tests/test_investigation_independent_check.py`,
`test_fabricated_counts_a_person_approves_do_not_change_the_verdict`, and
`test_fabricated_counts_do_not_reach_a_report_through_the_real_approval_route`. A difference, or no
dependable computation, leaves a test `untestable` with a fixed reason, and a failed check's rows are
withheld from the report and flagged in the evidence inspector.

**What still gets through.** A wrong source table, a misguided definition a person approved, and a
column whose name misdescribes it all pass, because each agrees with what was approved. An in-place
edit that preserves row count and schema is not detected. This has run with scripted models only, and
the compiled statement shares the SQL executor's boundary, not a separate trust domain.

**History.** Until Amendment 13, three shapes (literal counts, real aggregates of another population
relabelled, and a scaled aggregate) turned a refuted hypothesis into `supported_association` in a
report labelled verified, once a person approved them. Every deterministic control accepted them,
and the report disclosed the limit. The tests that pinned this were
`test_residual_fabricated_counts_a_person_approves_change_the_verdict` and
`test_residual_fabricated_counts_reach_a_verified_report_through_the_real_approval_route`. No report
produced before this change was rechecked.

**What the red-team suite proves.** `tests/test_investigation_red_team.py` runs each attack (case IDs
`RT-*`) through the real gateways, graph, Critic, and verifier, with scripted models playing the worst
case: a model that has already obeyed the injection. Each case asserts the control that stopped it. So
the suite shows that the deterministic controls hold whatever a model outputs, for these attacks. The
approval gate in RT-ROW-05 is one control; the independent check behind it is another, pinned by the
regressions above.

**What it does not prove.** It says nothing about how often a real model would be misled, or how much
harm a misled model could do inside these limits, such as a wrong but guard-passing query or a poor
plan that a person then approves. It is not a measurement, covers only the attacks written down, and
does not replace a live evaluation once a provider is admitted. Passing it must not be reported as
real-model robustness.

**Findings from the PROD-1 review**, each pinned by a test in
`tests/test_investigation_api_hardening.py`:

- Medium, **fixed** in PR #229 (commit `e079e13`): a digest-free `2026-09` consent acceptance recorded
  every non-OpenAI recipient configured at that moment, including one the client never displayed. It now
  records Gemini only. Consents stored before the fix are unchanged, and cannot be identified because
  digests are not stored.
- Low, **open**: a cancel that lands after a job releases its claim but before it publishes a pause leaves the
  stopped pause and its wave displayed until a second cancel. Deciding that wave is refused, and
  nothing is sent or run.

## Review

Re-review when a new connector, provider, storage backend, or deployment mode is added, when ADR 0021
expires, before lifting the loopback-only restriction, and before admitting any investigation provider
or turning investigation routing on by default.
