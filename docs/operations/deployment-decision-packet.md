# Deployment decision packet (DEP-1, #159)

**Status: decision input only. Nothing has been provisioned, purchased, or deployed.** Prepared on
2026-12-13 against `main` at `3a44269`; the SEC-2 rows were reconciled on 2026-12-17 against `main`
at `86c9207`, after SEC-2 (#250) merged as `ab22d90`. Prices were not re-read. Each statement
carries one label:

- **MEASURED**: a committed artefact or CI run records it.
- **IMPLEMENTED**: code and tests exist on `main`, but no deployed system has exercised them.
- **ESTIMATE**: arithmetic on public list prices, shown so that a reviewer can recompute it.
- **UNVERIFIED**: an assumption about a platform or a configuration that nobody has tested.

Prices change. Every figure below comes from a public price source read on **2026-12-13**, for US
East, in USD, before tax, without commitment discounts. Monthly figures use 730 hours.

## Recommendation in brief

1. **Classification.** The system remains a **local demonstration**. Do not label any environment
   `confidential_production`. The [offline review](investigation-deployment-evidence.md) blocks
   every production record on `main` (MEASURED by `tests/test_deployment_evidence.py`).
2. **Next tier.** The next achievable step is a **private test deployment**. It uses synthetic data
   only, is reachable only by named testers over a private path, and runs behind a live OIDC
   provider. It needs owner approval, an IdP tenant, and a paid subscription. None of these exist
   yet.
3. **Hosting.** For that tier, use **Option A: one Azure Linux VM running the existing Compose
   stack**. It keeps the single-process, local-volume design that the restart and backup evidence
   covers. The ESTIMATE is **about $41 to $72 a month** for infrastructure, excluding model
   spend, egress above any free allowance, and backup storage. See the
   [cost section](#hosting-options-and-estimated-monthly-cost).
4. **Public production** is out of reach until every item in the
   [public production column](#three-tiers-and-what-each-is-missing) is closed. The most
   important gaps are a live IdP test, TLS and HSTS, secret injection and rotation,
   per-visitor cost controls and an operations review.

## Three tiers and what each is missing

| Requirement | Local demonstration (current) | Private test deployment (next) | Public production |
|---|---|---|---|
| Network exposure | Loopback only (`127.0.0.1` port mapping, compose.yaml). IMPLEMENTED; MEASURED in containers CI | Private network or VPN only. No public listener. **Missing:** a host network design | TLS at the edge, WAF/anti-abuse, HSTS. **Missing:** nginx sends no HSTS header and has no per-IP limits |
| Identity | `API_AUTH_MODE=local`: one fixed identity with every capability | `API_AUTH_MODE=oidc` with a real IdP. IMPLEMENTED with signing-key stubs only. **Missing:** a live IdP check (#9 is open for exactly this) | Same, plus a reviewed role-assignment process and session policy |
| Data allowed | Synthetic or the operator's own data | **Synthetic only** | Confidential data, only after every row in this table is closed |
| Tabular and content encryption at rest | Optional SQLCipher (`APP_ENCRYPTION_KEY`) | Key required by the runtime. IMPLEMENTED by SEC-2 (#250): `API_AUTH_MODE=oidc` refuses to start without a valid `APP_ENCRYPTION_KEY` | Same, fail-closed. **Missing:** key custody and rotation evidence from a real host |
| Document index at rest | Local exact SQLite index ([ADR 0027](../adr/0027-local-exact-document-index.md)), SQLCipher-keyed when `APP_ENCRYPTION_KEY` is set. Chroma was removed by SEC-2 (#250) and is refused at startup | Keyed index required in OIDC mode. IMPLEMENTED; `service.started` reports `document_index_encrypted` | **Missing:** the release-image index canary and host evidence. pgvector would need its own assessment |
| In transit | Loopback HTTP | TLS on the private path (VPN or a reverse proxy with a private CA). **Missing** | Public TLS with automatic renewal and HSTS. **Missing** |
| Secrets | `.env` file on the developer machine | Key Vault or an equivalent store, injected at start and never written to disk. **Missing:** a Compose-to-vault integration (UNVERIFIED design) | Same, plus rotation. A new `APP_ENCRYPTION_KEY` makes earlier content unreadable, so rotation needs a re-encryption design. **Missing** |
| Model spend | Local caps, a consent gate and `LOCAL_ONLY_MODE` | Provider-side hard spend cap on a dedicated key, or `LOCAL_ONLY_MODE=true` | **Missing:** per-visitor quotas and a reviewed PROD-1 price entry. The registry is empty (#198) |
| Investigations | Routing off by default. Scripted adapters only | Keep routing off. Production execution reports `metering_unbounded` until PROD-1 | **Missing:** PROD-1, EVAL-2 measured evidence, acceptance and activation of durable checkpoints (implemented by #278, off by default; ADR 0025 is Proposed) |
| Backup and recovery | Audit backup/restore and workspace backup/verify/restore. IMPLEMENTED; audit path MEASURED in CI | Scheduled off-host copies, encrypted, with a restore drill. **Missing** | Same, plus RPO/RTO targets and immutable (WORM) audit archive. **Missing** |
| Observability | JSON telemetry, opt-in `/metrics` and OTLP, example alert rules | A scraper or log workspace, plus alert delivery to a person. **Missing** (#15 deferred the bundled profile) | On-call, SLO review and incident drills. **Missing** |
| Scale | One API process (ADR 0020/0022). Restart interrupts nonterminal investigations | Same. One VM, one replica | **Missing:** multi-process coordination. Not designed |

## Controls in detail

### Authentication and authorization (#9)

IMPLEMENTED and merged in slices #43 to #48: OIDC Bearer JWT verification, authorization code with
PKCE, an HttpOnly session cookie, CSRF and Origin checks, logout, roles taken only from the verified
`OIDC_ROLES_CLAIM` (`viewer`, `analyst`, `workspace_admin`), and auth audit events. Tenant scope is
derived from claims on the server.

#9 stays open on two items. Nobody has run sign-in, the claims-to-tenant mapping, logout and session
expiry against a live IdP. The decision to lift the loopback-only restriction also depends on that
check.

**Requirement for a private test:** an IdP tenant (for example Microsoft Entra ID), a client
registration and a redirect URI on the private host name. Run the #9 live check against them and
record the result before anyone else signs in. The repository has no test-only Keycloak profile.
#9 records that one was deliberately not built.

### Encryption

- **At rest, tabular data and conversations.** `app.db` and `content.db` use SQLCipher when
  `APP_ENCRYPTION_KEY` is a 64-character hex value (32 bytes). Startup reports
  `sqlite_encrypted` on `service.started`. IMPLEMENTED. In `API_AUTH_MODE=oidc` an unset or invalid key
  refuses startup (SEC-2, #250). **Gap:** local mode still accepts an unset key by design.
- **At rest, uploaded files and `metadata.db`.** These are plain files. Host or managed-disk
  encryption is the only control. Azure managed disks are encrypted with platform-managed keys by
  default, according to Azure documentation (UNVERIFIED here).
- **At rest, document index.** The default SQLite index (ADR 0027) is SQLCipher-keyed when a key is
  set and must be keyed in OIDC mode (SEC-2, #250). IMPLEMENTED. ADR 0021's waiver is narrowed to
  legacy Chroma directories left on disk; it expires 2027-01-31. Before a deployment that reuses an
  older volume, dispose of that legacy data or renew the waiver explicitly.
- **In transit.** Inside Compose, nginx proxies to the API over the private bridge network in
  plain HTTP. That is acceptable on one host. An external path needs TLS terminated by a reverse
  proxy or a platform edge, and that proxy also has to add HSTS.
- **Backups.** Workspace backups contain C2 user data, and audit backups contain tenant
  identifiers. Encrypt both before they leave the host.
- **Swap and core dumps.** Plaintext can reach swap or a crash dump. On a VM, disable core dumps
  for the container runtime and use encrypted swap or no swap (UNVERIFIED configuration).

### Secret management

Secrets are environment variables, never part of an image (`tests/test_container_config.py`). They
include `APP_ENCRYPTION_KEY`, `OIDC_CLIENT_SECRET`, `GEMINI_API_KEY` and `ANTHROPIC_API_KEY`. For
a VM, store them in Azure Key Vault and fetch them with the VM's managed identity at boot into a
tmpfs-backed environment file that Compose reads. Never commit that file or keep it on the persistent
disk. This design is UNVERIFIED.

Key Vault Standard costs **$0.03 per 10,000 operations**. A few hundred reads a month cost well under
$0.01 (ESTIMATE).

### Backup and recovery

- **Audit:** `ops/backup.{sh,ps1}` and `ops/restore.{sh,ps1}`. Restore verifies every hash chain
  before it restarts the API. MEASURED in containers CI. Rotation and archiving use
  `scripts.audit_maintenance` (IMPLEMENTED, unit-tested). The `docker compose exec` steps are not
  run in CI.
- **Workspace:** `scripts.workspace_backup backup|verify|restore` covers SHA-256 manifests,
  ownership checks and SQLite integrity checks. IMPLEMENTED and unit-tested. The `docker compose
  run` steps are not run in CI.
- **Missing for a private test:** a schedule (systemd timer or cron), an encrypted off-host
  destination (for example Blob storage with immutability for the audit archive), and one
  restore drill recorded with its date and commit.

### Observability

JSON telemetry goes to container logs (10 MB x 3 rotation). `METRICS_ENABLED` exposes `/metrics`,
and `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` exports traces. Both are opt-in and IMPLEMENTED.
`ops/alerts/bi-api.rules.yml` holds example Prometheus rules that are checked against the metric
families. The repository bundles no scraper, collector or receiver.

**Missing:** a log or metrics destination with a named recipient. On Azure that could be the Azure
Monitor agent writing to Log Analytics. The first 5 GB a month of Analytics Logs ingestion is listed
at $0, then **$2.30 per GB**, plus retention at $0.10 per GB-month (ESTIMATE inputs). Telemetry stays
allowlisted and content-free, so a hosted log store holds no C2 data, provided `DEBUG_LOG_RAW_CONTENT`
stays off.

### Retention

The workspace lifetime is `SESSION_RETENTION_HOURS` (default 24), and expiry runs the audited
deletion. Audit logs are kept until the operator archives them, and nothing deletes them
automatically. Container logs rotate. A private test should keep the 24-hour default and record an
audit archiving interval. Public production needs a written retention schedule and a deletion
procedure for backups (**missing**).

### Health checks

The API exposes `/health/live` and `/health/ready`. Readiness returns 503 when `/data` or `/audit`
stops accepting writes. The web container serves `/nginx-health`. Both images define a Docker
`HEALTHCHECK`, and Compose `--wait` gates on them. IMPLEMENTED and MEASURED in containers CI. A
platform health probe should target `/health/ready` through nginx (10 s proxy timeout).

### Rollback

[Migration and rollback](migration-and-rollback.md) covers recording the known-good SHA, checking
out, rebuilding, running `verify_audit` and running the smoke test. Metadata migrations are
forward-only. A build refuses a database written by a newer build, so rolling back across a migration
needs the pre-upgrade workspace backup.

**Missing for a hosted tier:** images built once and stored by digest in a registry, so rollback
redeploys a recorded digest instead of rebuilding from source.

### Deployment verification

`python scripts/compose_smoke.py --compose --expect-local-only` checks readiness, the upload,
profile, analysis and chat journey, reports, deletion, non-root and read-only containers, security
headers, restart recovery and audit chain continuity. MEASURED in the containers CI job. Against a
remote host, `--base-url` runs the HTTP part only. The `--compose` checks need local Docker access.
Then run the [offline persistence review](investigation-deployment-evidence.md) with the deployed
commit and image digest. The review blocks until such a record is captured from a real release.

## Hosting options and estimated monthly cost

Sizing inputs (MEASURED in [request budgets](request-budgets.md) and
[local containers](local-containers.md)): the API image is about 2.25 GB, and the process holds about
0.8 GB once the embedding model is resident. A 500,000-row analysis peaks at about 0.4 GB per
operation, and the docs ask for at least 4 GB for Docker. Concurrency is unbounded per process, and
Compose sets no memory limit.

The minimum is therefore **2 vCPU and 4 GiB** for a single user. Use **2 vCPU and 8 GiB** for a small
group of testers, which gives room for two concurrent heavy operations (ESTIMATE from the measured
per-operation peaks).

Price sources, all read on 2026-12-13:

- [P1] Azure Retail Prices API, the official public price feed, at
  `https://prices.azure.com/api/retail/prices`, filtered on `serviceName` and `armRegionName eq
  'eastus'`.
- [P2] [Azure Container Apps pricing](https://azure.microsoft.com/en-us/pricing/details/container-apps/)
  for the monthly free grant.
- [P3] [Fly.io pricing](https://docs.fly.io/about/pricing).

### Option A: one Azure Linux VM running the existing Compose stack (recommended for a private test)

| Line item | Input [source] | Formula | Monthly (ESTIMATE) |
|---|---|---|---:|
| VM, demo or idle: B2s, 2 vCPU, 4 GiB | $0.0416/h [P1]. The meter lists an end date of 2027-01-31 | 0.0416 x 730 | $30.37 |
| VM, small team: B2as v2, 2 vCPU, 8 GiB | $0.0752/h [P1] | 0.0752 x 730 | $54.90 |
| VM, small team alternative: B2ms, 2 vCPU, 8 GiB | $0.0832/h [P1] | 0.0832 x 730 | $60.74 |
| OS disk, E4 Standard SSD, 32 GiB | $2.40/month [P1] | flat | $2.40 |
| Data disk, E6 Standard SSD, 64 GiB (volumes and local backups) | $4.80/month [P1] | flat | $4.80 |
| Static public IPv4, Standard (only for a VPN endpoint, never for the app) | $0.005/h [P1] | 0.005 x 730 | $3.65 |
| Key Vault Standard | $0.03 per 10k operations [P1] | 1k ops ≈ 0.003 | < $0.01 |
| Log Analytics, 5 GB or less | $0 up to 5 GB, then $2.30/GB [P1] | 0 | $0.00 |
| **Total, demo or idle (B2s)** | | 30.37 + 2.40 + 4.80 + 3.65 | **$41.22** |
| **Total, small team (B2as v2)** | | 54.90 + 2.40 + 4.80 + 3.65 | **$65.75** |
| **Total, small team (B2ms)** | | 60.74 + 2.40 + 4.80 + 3.65 | **$71.59** |

The totals exclude internet egress, disk snapshots or Azure Backup, Blob storage for off-host
copies, and log ingestion above 5 GB. None of those were priced. Deallocating the VM outside test
hours removes the compute line, but the disks and IP are still billed. A Premium SSD (P6,
64 GiB, $10.21 a month [P1]) instead of the E6 data disk adds $5.41.

Fit: this is the deployment the repository already tests, with the same images, volumes, health
checks, smoke test and backup scripts. SQLite runs on a local block device. The trade-off is that
the operator owns OS patching, Docker updates, TLS and the VPN.

### Option B: Azure Container Apps, the managed container service

Consumption rates [P1]:

- vCPU: $0.000024 per second active, $0.000003 per second idle.
- Memory: $0.000003 per GiB-second.
- Free grant per subscription [P2]: 180,000 vCPU-seconds and 360,000 GiB-seconds a month.
- One month is 2,628,000 seconds.

| Line item | Formula | Monthly (ESTIMATE) |
|---|---|---:|
| API replica, 2 vCPU, always idle (minimum 1 replica) | (2 x 2,628,000 - 180,000) x 0.000003 | $15.23 |
| API replica, 2 vCPU, always active | (2 x 2,628,000 - 180,000) x 0.000024 | $121.82 |
| API memory, 4 GiB | (4 x 2,628,000 - 360,000) x 0.000003 | $30.46 |
| Web replica, 0.25 vCPU and 0.5 GiB, idle | 0.25 x 2,628,000 x 0.000003 + 0.5 x 2,628,000 x 0.000003 | $5.91 |
| **API and web, idle to fully active** | 15.23 + 30.46 + 5.91, up to 121.82 + 30.46 + 5.91 plus web activity | **about $52 to $158** |

[P1] also lists an "Environment Management Hour" meter at $0.10/h, effective 2026-09-01. Whether it
applies to a Consumption-only environment is UNVERIFIED. If it applies, it adds **$73.00** a month.

Fit: **this option needs rework before it can be used.** The only persistent volumes are Azure Files
(SMB or NFS). SQLite and SQLCipher locking on network shares is a known corruption risk, and the
repository has not tested it (UNVERIFIED). The SQLite metadata, content databases and document index
would need to move to Postgres, and ADR 0018 pgvector covers only the index. Scale-to-zero would also
add a cold model load of 7 to 11 s (MEASURED) to the first request.

### Option C: Fly.io Machines with a volume (PaaS)

| Line item | Input [P3] | Monthly (ESTIMATE) |
|---|---|---:|
| API Machine, shared-cpu-2x with 2 GB plus 2 GB extra RAM | $13.39 + 2 x $6.00/GB | $25.39 |
| API Machine, performance-2x, 4 GB (dedicated CPU) | listed | $66.00 |
| Web Machine, shared-cpu-1x, 256 MB | listed | $2.19 |
| Volume, 20 GB | 20 x $0.15 | $3.00 |
| Snapshots, 10 GB or less | first 10 GB free | $0.00 |
| Dedicated IPv4 (optional) | listed | $2.00 |
| Egress, 10 GB in North America or Europe | 10 x $0.02 | $0.20 |
| **Total, shared CPU** | 25.39 + 2.19 + 3.00 + 2.00 + 0.20 | **$32.78** |
| **Total, dedicated CPU** | 66.00 + 2.19 + 3.00 + 2.00 + 0.20 | **$73.39** |

Fit: one Machine with one attached volume matches the single-process design, and the platform edge
terminates TLS. Three points are UNVERIFIED: whether shared-cpu-2x accepts 4 GB, whether CPU
throttling on shared vCPUs holds the 30 s request budget, and how Fly secrets compare with Key Vault
custody. The edge is public by default, so a private test needs a private network or an allowlist
(UNVERIFIED configuration). It is not an Azure design, so it does not serve HIRE-3.

### Model-provider spend (all options)

There is no reviewed PROD-1 price entry: the S5c registry is empty (#198). Investigation execution
therefore stays `metering_unbounded`, and HIRE-3's model line cannot yet be derived as its acceptance
requires. The only dated figures are the historical Gemini 2.5 Flash list prices in
[release readiness](release-readiness.md): $0.30 and $2.50 per million input and output tokens,
read 2026-10-11, with a $0.50 local cap for one evaluation run. Use `LOCAL_ONLY_MODE=true` or a
dedicated key with a provider-side cap for any private test.

## Decisions needed from the owner

1. Approve or reject the **private test deployment** tier, the Azure subscription, and its
   spending limit. No provisioning happens without this approval.
2. Supply the IdP tenant for the #9 live check (issuer, client, redirect URI).
3. SEC-2 (#250) merged as `ab22d90` and replaced Chroma. Decide, before 2027-01-31, whether to
   dispose of any legacy Chroma data still on a volume or to renew ADR 0021's narrowed waiver.
4. Keep `INVESTIGATION_ROUTING_ENABLED` off by default. DEP-1's scope requires an explicit decision
   to change it, and the evidence that change needs (PROD-1 and EVAL-2) does not exist.

## Not verified

- No VM, container app or Fly Machine has run this stack. The containers CI job runs on a GitHub
  Linux runner, not on any of these hosts.
- Azure managed-disk default encryption, Key Vault injection through managed identity, Container Apps
  storage semantics for SQLite, the Environment Management meter, and Fly shared-CPU sizing and
  private networking are all taken from documentation or inference, not from tests.
- Prices are list prices on 2026-12-13 for US East. Egress, backup storage and taxes are excluded.
