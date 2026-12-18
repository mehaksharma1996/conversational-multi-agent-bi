# Walkthrough: append-only, hash-chained audit and content-free telemetry

*About 6 minutes. Code references are checked against the repository by
`tests/test_walkthrough_links.py`. Rechecked against `main` at `723d1a0`.*

See the [evaluation walkthrough](evaluation-evidence.md) for the checks that make recorded
investigation outcomes reviewable.

## The problem

A business-intelligence tool handles uploaded tables, policy documents, user questions and
model-written SQL. Operators need to know *what happened*, such as who uploaded, who approved a
query, and which workspace expired, without the audit trail or the logs becoming a second copy of
confidential content. Many systems leak data through their observability. This one should not.

## Design rule: deny by default, by name and by shape

Both channels use an allowlist, but the two answer different questions.

| | Telemetry | Audit |
|---|---|---|
| Purpose | Operations: latency, failures, counts | Accountability: consequential actions per tenant |
| Code | [`packages/observability/telemetry.py`](../../packages/observability/telemetry.py) | [`packages/governance/audit.py`](../../packages/governance/audit.py) |
| Event names | Must match a short lowercase pattern | Must be in `AUDIT_ACTIONS`. An unknown action is a programmer error |
| Attributes | Name in `ALLOWED_ATTRIBUTES` **and** value of the declared shape | The same rule through `packages/governance/audit.py::sanitize_audit_attributes` |
| Identity | `packages/observability/telemetry.py::tenant_reference`, a salted, truncated digest | Tenant ID, validated against a fixed pattern |
| Storage | JSON log lines, opt-in Prometheus `/metrics` and OTLP traces | Per-tenant JSONL files under the audit volume |

The shape check is what makes the allowlist hold. A string attribute must be a short token with no
whitespace, so a question, an excerpt or a SQL statement cannot be smuggled in under an allowed name.
A value that fails the check is **dropped and counted** (`dropped_attributes`), never stored
(`tests/test_observability.py::test_allowed_names_still_reject_free_text_values_and_wrong_types`).
The drop count is itself a metric, and
[`ops/alerts/bi-api.rules.yml`](../../ops/alerts/bi-api.rules.yml) turns it into the
`BiTelemetryAllowlistViolation` alert. A privacy regression therefore becomes an operational
signal instead of a silent leak.

## Tamper evidence: a hash chain per tenant

`packages/governance/audit.py::JsonlAuditSink` appends one JSON object per event. Each record holds
a sequence number, `prev_hash` and `hash`, where `hash` is SHA-256 over the canonical record
including the previous hash, starting from `GENESIS_HASH`. Editing, deleting or reordering a record
breaks the chain:

```powershell
python -m scripts.verify_audit /audit --require-files   # exit 1 on any broken chain
```

- **Rotation without breaking proof.** Full files are sealed as numbered segments, and the chain
  continues across them. Pruning moves old segments to an archive and writes an anchor, so the
  retained chain still verifies
  (`tests/test_audit_rotation.py::test_pruning_archives_old_segments_and_the_retained_chain_still_verifies`).
- **Restarts.** The sink resumes the chain from the last record
  (`tests/test_governance_audit.py::test_jsonl_sink_continues_chain_after_restart_and_detects_tampering`).
- **Isolation.** Tenants never share a file, and a tenant ID that could traverse paths is refused
  (`tests/test_governance_audit.py::test_jsonl_sink_refuses_path_traversal_tenant_ids`).
- **Deletion does not erase accountability.** Audit files live outside the workspace deletion scope
  (`tests/test_governance_audit.py::test_audit_files_live_outside_workspace_deletion_scope`).
- **Operations.** `ops/backup.*` and `ops/restore.*` back up the audit volume. Restore verifies
  every chain before restarting the API, and the containers CI job exercises this.

## Evidence

- **MEASURED.** Unit tests above, plus the CI `containers` job, which checks that the audit chain
  continues across an API restart and survives backup and restore
  ([local containers](../operations/local-containers.md)).
- **IMPLEMENTED, not deployed.** Prometheus metrics, OTLP export and the example alert rules. No
  scraper, collector or alert receiver is bundled or has been run against a live system
  ([SLOs](../operations/slos.md)).

## Trade-offs and known limitations

- **Tamper-evidence, not immutability.** Anyone with write access to the volume can rewrite a whole
  chain consistently. Proving history needs an off-host, write-once copy, and none is configured.
- **Single process.** The sink serializes writes with an in-process lock. Several API processes
  writing one tenant's file are not coordinated, which is one reason the deployment is one process
  ([ADR 0022](../adr/0022-durable-workspace-metadata.md)).
- **Content-free has a cost.** An incident investigation gets request IDs, operation names, error
  categories and counts, never the failing question or SQL. That is deliberate
  ([ADR 0007](../adr/0007-observability-privacy.md)), and it makes some debugging slower
  ([incident guide](../operations/incident-debugging.md)).
- An anchor proves where a retained chain starts. It does not prove what the archived segments
  contained, so the archive must be kept.

## What I would do next

- Ship audit segments to object storage with an immutability policy, and verify the chain from
  there on a schedule.
- Add a signed checkpoint, a periodic hash published outside the host, so that rewriting the whole
  chain is detectable too.
- Bundle an optional, loopback-only metrics profile so the alert rules can be exercised end to end.
