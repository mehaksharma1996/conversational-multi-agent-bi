# Investigation deployment evidence (DEP-1)

**Release status: blocked.** The [Compose stack](../../compose.yaml) at `723d1a0` is a
single-operator, loopback-only development environment. The checks below exercise a proposed
review record with synthetic data. They neither configure a server nor verify a deployed system.

## Offline persistence review

Run from the repository root in the locked Python environment.

```powershell
python -m scripts.run_pytest --target tests/test_deployment_evidence.py -q
```

[The validator](../../scripts/deployment_evidence.py) returns fixed blocker codes. An empty tuple
means only that the supplied facts satisfy this persistence review. It cannot authenticate the
facts. Use a single build, process start and disposable synthetic workspace for each record.
Record the commit, image digest, date and reviewer alongside the record. Never attach keys,
environment dumps, raw events, database files, document content or user data.

| Review field | Required evidence |
| --- | --- |
| `deployment_class` | Explicit owner declaration of `local`, `synthetic` or `confidential_production`. Missing or unknown declarations block review. |
| `api_auth_mode` | Effective `local` or `oidc` setting. A local identity blocks production and cannot waive encryption. OIDC retains the interim SEC-2 encryption requirement. |
| `key_valid` | Trusted startup verification that `APP_ENCRYPTION_KEY` decodes to 32 bytes and the intended encrypted store opens. Record only the boolean. |
| `document_index_backend` | The SEC-2 SQLite evidence path requires `sqlite`. `chroma` was removed by SEC-2 and is refused at startup; pgvector needs its own assessment. |
| `sqlite_encrypted`, `document_index_encrypted` | Both booleans must be true on the same SEC-2 `service.started` event. Configuration intent alone cannot establish on-disk encryption. |
| `index_canary_passed` | Fresh synthetic index round-trip succeeds with the intended key, rejects missing and incorrect keys without modification, and the plaintext marker is absent from the index and sidecars. A skipped scan leaves this field unset. |
| `commit`, `image_digest` | Production only: the 40-character lowercase commit SHA and the `sha256:` digest of the release image the record describes. A tag such as `api:local` does not qualify. |

For confidential production all rows apply regardless of provider or `LOCAL_ONLY_MODE`.
Unkeyed local or synthetic use with local identity may omit the encryption rows (`key_valid` through
`index_canary_passed`) and the provenance row. A record that is not a mapping, or a declaration that is
not a plain string from the allowed set, blocks review. These fields are
review inputs, **not runtime environment variables**. Before deployment, integrate explicit
classification into startup and every storage opener, verify key failure without fallback and
repeat the canary against the release image. Preserve [ADR 0021](../adr/0021-vector-store-encryption-waiver.md)
without extending its scope. Review encrypted backups, swap, core dumps and peak process memory
against the host budget, including native allocations outside the vector cache.

**Current state: no production record exists.** SEC-2 (#250, merged as `ab22d90`) made `sqlite`
the default `DOCUMENT_INDEX_BACKEND`, refuses `chroma` at startup and added
`document_index_encrypted` to `service.started`. The schema-level blockers above are therefore no
longer structural, but nothing has been deployed: no record has been captured from a release image,
key custody, OIDC provider or host. The review must keep blocking `confidential_production` until
such a record exists. The deployment options and the tier requirements are in the
[deployment decision packet](deployment-decision-packet.md).

## Evidence still required

- **DEP-1 (#159).** One process per workspace root is enforced: the API holds an exclusive lock on
  the storage root, and a restore takes the same lock ([restore quiescence](local-containers.md#backup-and-restore-workspace-state)).
  Restart interrupts nonterminal investigations unless durable checkpoints are explicitly enabled.
  Specialists execute sequentially unless INV-13 (#150) is enabled, and it is not implemented. Keep
  routing off by default pending explicit owner approval. The containers CI job runs a scripted
  investigation through nginx and the API image with the test-only `compose.e2e-investigation.yaml`
  overlay (plan approval, a stale digest and a duplicate decision refused, the SQL wave approval, one
  report, a rejected plan with no SQL wave, and no model call), after checking that the image itself
  carries no test code. Main run [50217758357](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/runs/50217758357) passed it. That is scripted evidence, not a model result: review SEC-1, UI-6c, UI-7,
  EVAL-2 and PROD-1 evidence before a real-model readiness claim.
- **HIRE-2 (#205).** Retain EVAL-1 scripted results separately from EVAL-2 measured comparisons
  and indicative benchmarks. Regenerate all tables from committed inputs including failures,
  refusals, scoring rules, model, date, commit, sample size and cost basis. Include concurrency
  only with EVAL-3 evidence.
- **HIRE-3 (#206).** After provider selection, map the API, nginx/web, storage, identity, key
  custody, audit retention and monitoring to a reviewed Azure design. Estimate idle and small-team
  costs separately with dated prices, formulas, reviewed PROD-1 rates and bounded budgets.
  List assumptions still unverified in Azure. Local CI establishes no cloud deployment evidence.
- **HIRE-4 (#207).** Reconcile the hygiene inventory without deleting anything. After HIRE-1
  through HIRE-3, verify walkthrough links against main and describe limits and next steps for
  provider metering, SQL approval and evaluation evidence. Track cleanup approvals per item.

## Confidential release evidence

Use `confidential_release_blockers` from [the validator](../../scripts/deployment_evidence.py).
It composes the persistence review with these additional fields. Keep source references privately
with the reviewer and use the same commit and image digest throughout.

| Field | Record only after verifying |
| --- | --- |
| `backup_consistency` | `quiesced` if the backup procedure enforces a stopped or idle writer throughout capture, or `consistent_snapshot` if the source stores share a verified consistency boundary. Rehearse restore into a disposable workspace and check isolation, retention and integrity separately. |
| `legacy_plaintext` | `absent`, `removed` or `migrated_and_plaintext_removed` after inventorying the original files, sidecars, export paths and retained backup copies. |
| `model_execution` | `disabled` after proving the profile cannot call a provider, or `bounded_verified` only after the reviewed exact-provider contract and budgets are exercised. Disabled mode provides no real-model readiness evidence. |
| `mcp_journal` | `mcp_disabled` when the profile has no MCP surface, or `restrictions_verified` after exercising the applicable read-only journal policy. |
| `oidc_authorization_verified` | Successful live IdP sign-in and denied cross-tenant or insufficient-role operations in the intended configuration. |
| `scripted_containers_smoke_passed` | A recorded scripted investigation in the containers CI overlay, with the normal image verified free of scripted providers. |

In the locked Python environment, run
`python -m scripts.run_pytest --target tests/test_deployment_evidence.py` for synthetic controls.
Use `python -m scripts.deployment_evidence <redacted-evidence.json>` for a particular record.
Exit 0 means the supplied facts pass this check, 1 reports blockers, and 2 refuses unreadable
or ambiguous JSON. The output contains only fixed blocker codes. A passing record does not establish
deployment authorization. Owner review, exact-build evidence and protected green main remain required.

### Backup restore and pending approvals

INV-12 durable recovery is implemented (#278) and off by default. Treat its restore-marker behavior
as part of the exact-build restore rehearsal. Rehearse an archive containing both a pending approval
since cancelled on the source system and a valid terminal report. Interrupt reconciliation
before the marker clears and restart. The service must not serve until invalidation is durable.
The restored pending approval must remain unusable and the terminal report must remain intact.
Keep this evidence distinct from the existing quiescence or consistent-snapshot evidence.
See [ADR 0025](../adr/0025-durable-encrypted-investigation-checkpoints.md).
