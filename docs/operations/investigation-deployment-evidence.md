# Investigation deployment evidence (DEP-1)

**Release status: blocked.** The [Compose stack](../../compose.yaml) at `3a44269` is a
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
| `document_index_backend` | The SEC-2 SQLite evidence path requires `sqlite`. Chroma and pgvector need their own assessment. |
| `sqlite_encrypted`, `document_index_encrypted` | Both booleans must be true on the same SEC-2 `service.started` event. Configuration intent alone cannot establish on-disk encryption. |
| `index_canary_passed` | Fresh synthetic index round-trip succeeds with the intended key, rejects missing and incorrect keys without modification, and the plaintext marker is absent from the index and sidecars. A skipped scan leaves this field unset. |

For confidential production all rows apply regardless of provider or `LOCAL_ONLY_MODE`.
Unkeyed local or synthetic use with local identity may omit the last four rows. These fields are
review inputs, **not runtime environment variables**. Before deployment, integrate explicit
classification into startup and every storage opener, verify key failure without fallback and
repeat the canary against the release image. Preserve [ADR 0021](../adr/0021-vector-store-encryption-waiver.md)
without extending its scope. Review encrypted backups, swap, core dumps and peak process memory
against the host budget, including native allocations outside the vector cache.

## Evidence still required

- **DEP-1 (#159).** Keep one process per workspace root. Restart interrupts nonterminal
  investigations. Specialists execute sequentially. Keep routing off by default pending explicit
  owner approval. Record a scripted investigation through the test-only Compose overlay in
  containers CI, verify the normal image excludes test providers, and review SEC-1, UI-6c,
  UI-7, EVAL-2 and PROD-1 evidence before a real-model readiness claim.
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
