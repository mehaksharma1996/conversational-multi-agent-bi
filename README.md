# Conversational BI with Evidence in View

### A review-first AI workbench for asking business questions across tables and policy documents

[![CI](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/workflows/ci.yml/badge.svg)](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12-3.14](https://img.shields.io/badge/python-3.12--3.14-3776ab.svg)
![React + FastAPI](https://img.shields.io/badge/React%20%2B%20FastAPI-LangGraph-61dafb.svg)

Upload CSV or Excel data and PDF policies, ask questions in plain language, and inspect the sources,
SQL, result rows, and safeguards behind each answer. The primary product is a React workbench over a
versioned FastAPI API. LangGraph coordinates deterministic analytics, guarded SQL, document
retrieval, conversational memory, and hybrid policy-to-data workflows. Streamlit remains an isolated
[legacy developer interface](docs/operations/streamlit-developer-environment.md).

Models interpret language; deterministic code owns access control, query safety, evidence checks,
approval boundaries, and calculations. These checks have limits: a query can pass all of them and still
answer the wrong question ([boundaries](#boundaries-stated-plainly)).

<p align="center">
  <img src="docs/assets/portfolio/06-approved-hybrid-result.png" alt="Hybrid policy answer showing the generated SQL and a deterministic result of 13 matching transactions" width="900">
</p>

*Authentic capture from the automated browser journey. The journey uses a deterministic scripted
provider, so it demonstrates the product workflow and guardrails, not live-model accuracy.*

[View the complete six-screenshot portfolio sequence.](docs/portfolio-screenshots.md)

## Start here

| To... | Read |
| --- | --- |
| Understand what it does | [A business question, traced end to end](#a-business-question-traced-end-to-end) · [Portfolio walkthrough](docs/portfolio-walkthrough.md) · [How to inspect an answer](#how-to-inspect-an-answer) |
| Run it locally | [Run it locally](#run-it-locally) · [Local container operations](docs/operations/local-containers.md) |
| Reproduce the offline investigation demo | [Multi-agent investigations](#multi-agent-investigations) · [Investigation guide](docs/investigation.md) |
| Explore architecture and decisions | [System overview](docs/architecture/system-overview.md) · [ADR index](docs/adr/README.md) |
| Browse all documentation | [Documentation index](docs/README.md) |
| Review evaluation and security evidence | [Evaluation methodology](docs/governance/evaluation.md) · [Threat model](docs/security/threat-model.md) · [Release readiness](docs/operations/release-readiness.md) |
| Check limitations | [Boundaries, stated plainly](#boundaries-stated-plainly) · [What is not production-ready](docs/investigation.md#what-is-not-production-ready) |

## A business question, traced end to end

Imagine an operations manager asking: **How many transactions meet the fulfillment escalation
rule?** The uploaded policy says that a fulfillment time of 10 days or more requires escalation.
The workbench:

1. retrieves the relevant PDF passage and produces a source-linked policy answer;
2. extracts the attributable predicate `fulfillment_days >= 10`;
3. drafts SQL, checks that it is a single read-only statement, and compares its `WHERE` clause with
   the extracted predicate;
4. optionally pauses before execution so a person can approve, reject, or edit the query;
5. rechecks the approved or edited query, runs it read-only within table, column, and function
   allowlists, and calculates the result from rows;
6. returns **13 matching transactions** in the committed 2,400-row synthetic dataset.

The sequence matters: policy evidence is retrieved before criteria are extracted, and validated SQL
is approved before it can execute. A rejected query does not run, and neither does one whose `WHERE`
clause does not match the extracted conditions. If no condition survives extraction, there is nothing to
compare: the query still runs, and the answer says the policy check was not evaluated. The
[eight-minute walkthrough](docs/operations/demo-walkthrough.md) reproduces the full scenario.

## How to inspect an answer

Answers take different routes, so check only the evidence that applies to the answer shown:

1. **Sources (document and hybrid).** Open each cited excerpt and page. A verified citation points
   at retrieved text; it does not prove the source is correct.
2. **Criteria (hybrid).** Compare each extracted condition, such as `fulfillment_days >= 10`, with
   the policy wording; *What was checked* reports how many were compared with the SQL.
3. **SQL (table and hybrid).** Read the query. Safety checks confirm it is read-only and within
   allowed tables, columns, and limits, not that it answers the right question.
4. **Approval (when required).** Review the query before it runs; an edited query repeats the safety
   and policy checks and may fall back to a document-only answer.
5. **Rows and calculations.** Check the returned rows and the deterministically calculated result
   rather than relying on the model's explanation alone.

Scripted runs demonstrate these checks, not live-model accuracy; the
[demo walkthrough](docs/operations/demo-walkthrough.md) steps through each one.

## What makes the system useful

- **Bounded agent orchestration.** LangGraph routes table, document, memory, hybrid, and unsupported
  questions. Schema-constrained model outputs receive at most one repair; invalid paths fail safely.
- **Guarded SQL execution.** A model may draft one read-only `SELECT` or CTE, but parser checks,
  table/column/function allowlists, SQLite's authorizer, a read-only connection, a 500-row cap, and a
  five-second deadline decide what runs.
- **Grounded document retrieval.** Dense search and BM25 are fused behind a relevance gate, with an
  optional local reranker. Citation numbers and quoted substrings are checked against retrieved text.
- **Policy-to-SQL predicate check.** On hybrid questions, conditions traced to a policy excerpt are
  compared with the query's `WHERE` clause. A missing, conflicting, or unjustified condition causes a
  document-only fallback. The check needs at least one extracted condition and covers only `WHERE`,
  so it does not show that the whole query applies the policy
  ([limits](docs/architecture/policy-sql-predicate-verification.md#known-limitations)).
- **Human approval at the execution boundary.** Hybrid SQL can pause at a server-owned checkpoint.
  Edited SQL passes the complete safety and policy validation path again.
- **Deterministic decision support.** Profiles, trends, anomaly candidates, classifier metrics,
  report generation, identity/tenant controls, audit records, and evaluation gates do not depend on
  a model agreeing with a prompt.

This is not an autonomous agent consensus system. It is a bounded workflow that keeps model
proposals inspectable and places guarantees in code.

## Architecture at a glance

![System architecture: an analyst uses a React workbench that calls a FastAPI service. The service enforces identity, tenant, and consent gates and hands questions to a LangGraph orchestrator. The orchestrator routes to a guarded SQL path with optional human approval and a read-only SQLite workspace, or to a document RAG path over a vector index. Models only propose; allowlisted observability writes a hash-chained audit log.](docs/architecture/system-architecture.svg)

The React client talks to a versioned FastAPI service. Identity, tenant scope, and consent are enforced
before any question reaches the LangGraph orchestrator, which routes it to the guarded SQL path, the
document RAG path, or both for hybrid questions. The model provider only proposes routes, answers,
criteria, and SQL; code validates and executes, and the result summary is computed without the model.
Observability is allowlisted and the audit log is hash-chained. The API, orchestration, and
workspace stores run in one local process; hosted model providers are used only after consent.

The distinctive path is hybrid policy-to-SQL: policy text is retrieved and cited first, criteria are
extracted and checked against the excerpts, and the drafted SQL must pass the safety check. Its `WHERE`
clause is then compared with the extracted conditions. A mismatch stops the query; if no condition
survived extraction, the query continues with a caveat. Both checks repeat after optional human
approval, and the query runs read-only.

![Hybrid policy-to-SQL workflow: the analyst question is routed, document evidence is retrieved and a cited answer is drafted and citation-checked, criteria are extracted and kept only if sourced, SQL is drafted, then the SQL safety check and policy-to-SQL check run in that order. Optional human approval leads to rejection or a repeat of both checks; SQL that is not refused runs read-only and a deterministic result is returned; a refused query returns a documents-only answer without a table query. Not shown: when no criteria survive extraction, the policy check is not evaluated and the SQL still runs with a caveat.](docs/architecture/hybrid-policy-to-sql-workflow.svg)

The [system overview](docs/architecture/system-overview.md) has the full route lifecycle, storage
paths, trust boundaries, and local container topology. The diagrams were generated with Archify; their specifications, with
per-node source-line citations, are under [`.archify/`](.archify/).

## Multi-agent investigations

Some questions need more than one query, such as "Why did customer churn increase last quarter?" An
investigation has models propose hypotheses and SQL, a person approve the plan and each batch of SQL,
and deterministic code run the work and decide the verdicts. Each hypothesis test's counts must match a
computation compiled from the approved specification, so a read-only statement that invents or
relabels numbers leaves that test `untestable`. That check shows agreement with the authorized source
table. It does not show that the source data is accurate.

**Investigation verification uses scripted models.** Investigation routing and durable checkpoints
are off by default. No real provider is currently admitted for live investigation execution, and
unbounded metering fails closed with `metering_unbounded`. The results below are scripted evidence,
not real-model performance. Live investigation model acceptance remains open.

After the [native dependency setup](#run-it-locally), reproduce the scripted churn investigation
from the repository root without Docker, a model key, or paid inference:

```powershell
python -m tests.e2e.investigation_demo
```

This assumes the virtual environment is active. On Windows without activating it, run
`.\.venv\Scripts\python.exe -m tests.e2e.investigation_demo` instead.

It runs through the FastAPI application with scripted model outputs, approves over HTTP, shows a forged
count being rejected, and compares the result with a committed expected file. The
[investigation guide](docs/investigation.md) explains the architecture, the expected output, the
[evaluation evidence](docs/investigation.md#evaluation-what-the-numbers-mean), and
[what is not production-ready](docs/investigation.md#what-is-not-production-ready).

## Evidence and engineering depth

- **85 deterministic evaluation cases** ([scripted](evals/v1/baseline.json); regenerate with
  `python -m scripts.run_evaluations`) cover routing, SQL, retrieval, hybrid policy checks, injection
  handling, tenant isolation, privacy, recovery, and the read-only MCP surface using scripted
  providers through the real guards.
- **43 investigation trajectory cases** ([scripted](evals/investigation/v1/trajectory-baseline.json);
  regenerate with `python -m tests.e2e.investigation_trajectory_runner`) run the real investigation
  graph. A pass means the application still handles those scripted outputs as recorded. It is not an
  accuracy rate.
- **37 Chromium journeys** ([scripted provider](apps/web/e2e/real/); list them with
  `E2E_REAL_STACK=scripted npx playwright test --list`) exercise the React client and real API,
  including upload, schema review, PDF citations, approval and safe editing, investigations, restart
  recovery, export, and phone-width layout.
- **Container CI** builds and scans digest-pinned non-root images, starts the Compose topology, checks
  hardening and recovery, and runs browser journeys. pgvector, OpenAPI compatibility, dependencies,
  licenses, and secrets have separate checks.
- **Authentication and durability** are covered by deterministic tests for JWT/OIDC flows, PKCE,
  sessions, CSRF/Origin checks, capabilities, tenant isolation, migrations, backup/restore, and
  single-process workspace recovery.
- **Live-model evidence is a few single runs, and the two recorded answers differ.** Asked how many transactions meet
  the fulfillment escalation rule, an early free-tier Gemini run answered **45 instead of 13** (recorded
  in the message of commit `46e70a6`, which changed routing in response). A later controlled run
  returned 13 on the hybrid path (recorded in commit `cb23fc6`). Neither report file is committed,
  repeated live runs have not been made, and neither run is a success rate or an investigation. See
  [both runs](docs/operations/release-readiness.md#live-runs-of-the-fulfillment-escalation-count).

See [release readiness](docs/operations/release-readiness.md) for evidence classes and caveats, and
the [portfolio walkthrough](docs/portfolio-walkthrough.md) for the deterministic/model boundary.

## Run it locally

**Docker Compose.** Start the React workbench and FastAPI on loopback for deterministic analysis.
Local-only mode disables hosted model calls. Regular PDF indexing may download the embedding model
on first use.

```powershell
$env:API_AUTH_MODE = "local"
$env:LOCAL_ONLY_MODE = "true"
docker compose up -d --build --wait
# Open http://127.0.0.1:8080
```

Upload `sample_data/retail_operations.csv`, confirm the schema, and run deterministic analysis.
Stop while retaining data with `docker compose down`. See
[local container operations](docs/operations/local-containers.md) for backup, restore, upgrades, and
the intentional `docker compose down -v` reset.

**Native Windows.** Use CPython 3.12 and Node.js 24.14.1 (`.nvmrc`). Run setup from the repository
root in PowerShell, then start the API and frontend in separate terminals from the same directory.

```powershell
# One-time setup
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
npm.cmd --prefix apps/web ci

# API terminal
$env:PYTHON_DOTENV_DISABLED = "1"
$env:API_AUTH_MODE = "local"
$env:LOCAL_ONLY_MODE = "true"
.\.venv\Scripts\python.exe -m uvicorn --factory apps.api.runtime:create_runtime_app --host 127.0.0.1 --port 8000

# Frontend terminal, once http://127.0.0.1:8000/health/ready returns HTTP 200
npm.cmd --prefix apps/web run dev -- --host 127.0.0.1
# Open http://127.0.0.1:5173
```

Stop the frontend and API with Ctrl+C in their respective terminals.

**Scripted retail demo.** Use these commands in the API terminal in place of the regular API
startup, and use the same frontend command. The demo uses synthetic data, scripted responses and
local test embeddings. After setup it needs no Docker, cloud credentials or paid model calls.

```powershell
$env:PYTHON_DOTENV_DISABLED = "1"
$env:HF_HUB_OFFLINE = "1"
$env:E2E_DATA_DIR = Join-Path (Get-Location) ("work\retail-demo-" + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m uvicorn --factory tests.e2e.retail_app:build_app --host 127.0.0.1 --port 8000
```

Choose **Load demo data and policy**, confirm the schema, and follow the scripted walkthrough.
[Browser walkthrough](docs/operations/demo-walkthrough.md#script) · [Sample data and expected results](sample_data/README.md)

## Boundaries, stated plainly

- This is a **local, single-node workbench**, not a public deployment. The bundled stack is
  loopback-only; live identity-provider integration, TLS, anti-abuse controls, hosted storage, and
  per-user cost controls have not been validated.
- Safe SQL is not necessarily correct SQL. The policy check does not cover selected expressions,
  aggregation, `HAVING`, `LIMIT`, unions, or subqueries. The UI exposes the query, rows, citations,
  and limits so a person can review the evidence before acting.
- Prompt injection is mitigated by untrusted-context labelling and deterministic output checks, not
  eliminated. A valid citation proves a mapping to retrieved text, not that the source is true.
- The default document index stores vectors in SQLite and searches them with NumPy. With
  `APP_ENCRYPTION_KEY` set, the SQLite index is encrypted with SQLCipher. The app refuses legacy
  Chroma indexes and asks users to re-upload their PDFs. Legacy files may remain on disk under the
  [documented waiver](docs/adr/0021-vector-store-encryption-waiver.md).
- SQLite recovery is designed for one API process. Only eligible investigation plans awaiting
  approval can be restored with opt-in checkpoints, durable metadata and an encryption key.
  Restored plans require fresh approval. Running work and pending SQL approvals do not resume.
  [Checkpoint evidence](docs/architecture/investigation-checkpoint-acceptance.md)
- Anomaly and classifier outputs are review candidates; they do not prove fraud, misconduct,
  causality, or eligibility. Calibrated multi-run live-model evaluation remains open.

## Explore the engineering

[Multi-agent investigations](docs/investigation.md) ·
[Architecture and trust boundaries](docs/architecture/system-overview.md) ·
[Policy-to-SQL verifier](docs/architecture/policy-sql-predicate-verification.md) ·
[Evaluation methodology](docs/governance/evaluation.md) ·
[Threat model](docs/security/threat-model.md) ·
[ADR index](docs/adr/README.md) ·
[Read-only MCP server](docs/operations/mcp-server.md)

Licensed under the [MIT License](LICENSE).
