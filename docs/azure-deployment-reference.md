# Azure deployment reference and monthly cost model

HIRE-3 ([#206](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/206)).
Design based on the December 13 DEP-1 decision packet, and reconciled with main at `723d1a0`. The two profiles
below are proposals. The exercised deployment boundary is local Compose. No cloud environment
or provider traffic was used for this document.

## Runtime and hosting

| Component | Low-cost demonstration | Confidential production target |
| --- | --- | --- |
| Browser and API | Keep local Compose for routine demonstrations. If Azure hosting is approved, use one scheduled Linux VM, 2 vCPU and 4 GiB as the sizing assumption, with the existing nginx frontend and API images on a private bridge. Use synthetic data and private access by named operators. | A single-writer Linux VM in a private subnet, starting at 2 vCPU and 8 GiB pending load and recovery trials. Keep nginx and FastAPI on the same VM. Terminate TLS with nginx and allow access only from an approved private client network or point-to-site VPN. No public API listener. |
| Identity and network | Local auth belongs to the loopback profile. A hosted private test uses an Entra ID OIDC registration if more than the single operator needs access, subject to DEP-1's OIDC and encryption gates. Keep investigation routing off and provider access disabled. | Entra ID OIDC through the existing browser session flow, validated tenant and role claims, TLS, CSRF protections and admin/operator separation. Use private DNS, network security groups and private endpoints for supported storage and vault paths. Review outbound rules for Entra and separately approved provider recipients. |
| Secrets | Keep demonstration credentials out of images and persistent project files. Use a VM managed identity with scoped Key Vault reads if the Azure profile needs secrets. | VM managed identity reads the app encryption key, OIDC secret and approved provider credentials from Key Vault. Inject at startup into volatile host storage with tightly scoped permissions. Treat application key replacement as a data migration and drill rollback. |
| Workspace and document data | Local mounted block storage for disposable uploads, SQLite and the local exact document index. Retain synthetic data only on any hosted rehearsal. | Encrypted managed data disks for uploads, metadata, audit and volumes. Require application-level SQLCipher for confidential stores and the SEC-2 local exact document index, with wrong/missing-key refusal and evidence tied to the build. Resolve legacy plaintext before cutover. |
| Backup and audit | Keep verified examples and regenerate disposable workspace contents. For rehearsal backups, use synthetic data and the local verification commands. | Use a quiesced workspace backup or a proven consistent snapshot, then write encrypted off-host backup copies to Azure Blob Storage. Verify restoration with the matching key and image digest. Archive hash-chain-verified audit segments to a separate immutable Blob container using a reviewed retention policy. Keep deletion and retention rules distinct for workspace and audit data. |
| Observability | Local allowlisted logs and existing health routes. Use Log Analytics only if needed, with capped ingestion and short retention. | Azure Monitor and Log Analytics receive allowlisted operational data only. Track readiness, disk capacity, container restarts, backup age, authentication refusals and consumption. Give alert delivery and restore evidence a named operational owner. |
| Deployment | Use the existing digest-pinned images and local Compose smoke flow. If hosted, deploy an approved image digest and schedule deallocation between sessions. | Build and scan in protected CI. Publish approved digests to Azure Container Registry through a federated deployment identity. Deploy only reviewed digests to the private VM with readiness and rollback evidence. Restore from a verified pre-upgrade backup when metadata migration prevents image-only rollback. |
| Inference and MCP | Keep the hosted demo offline with respect to model providers. Document embedding remains local. MCP is a stdio tool for the operator, outside ingress. | Admit only reviewed bounded model execution, with scoped consent and usage budgets. Keep MCP outside public and private web ingress and enforce the applicable journal restrictions before enabling it for operators. The developer-only Streamlit surface is outside both hosted profiles. |

This design retains SQLite's local block-device and one-writer assumptions. Container Apps with a
mounted network share would change the storage and locking model. Azure Database for PostgreSQL with
pgvector could replace vector indexing after a separate design review. The current pgvector adapter
does not migrate workspace metadata, conversations or decisions. The one-VM design has a restart
window and no failover guarantee. [Managed disk encryption](https://learn.microsoft.com/en-us/azure/virtual-machines/disk-encryption)
and [Blob immutability](https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-storage-overview)
are platform features. The repository has no Azure validation for those configurations.

## Monthly USD model

East US (`eastus`), Linux pay-as-you-go, 730 hours per full month, before tax. The DEP-1
packet captured its inputs on **2026-12-13**. On **2026-12-16**, the public Azure Retail
Prices API returned the same East US rates for Linux B2s, E4 LRS and E6 LRS disk capacity,
and Standard Key Vault operations. Those are public list meters, not subscription quotes.
The B2s meter ends on **2027-01-31**. Small-team inputs and other meters remain historical
estimates or planning assumptions. [Azure Retail Prices API](https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices)

| Line | Demo estimate | Small-team confidential target estimate | Public price source |
| --- | ---: | ---: | --- |
| Compute | 40 h × $0.0416 = $1.66; 730 h idle comparison $30.37 | 730 h × $0.0752 = $54.90 | [Retail](https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices) |
| Persistent disks | Standard SSD LRS E4, 32 GiB, $2.40 + E6, 64 GiB, $4.80 = $7.20 in capacity meters | E4 $2.40 + P6 $10.21 = $12.61 | [Managed Disks](https://azure.microsoft.com/en-us/pricing/details/managed-disks/) |
| Key Vault | 1,000 operations × $0.03 / 10,000 = $0.003, if used | Same indicative volume; add any key/certificate meters once chosen | [Key Vault](https://azure.microsoft.com/en-us/pricing/details/key-vault/) |
| Monitoring | $0 assumed within the packet's 5 GB allowance | 10 GB ingestion assumption; max(0, 10 − confirmed free GB) × current ingestion rate + excess retention. Packet illustration with its 5 GB and $2.30/GB inputs gives $11.50 before retention | [Azure Monitor](https://azure.microsoft.com/en-us/pricing/details/monitor/) |
| Backup and audit | $0 if the demo is disposable | Stored GB-month × chosen tier rate + storage operations, restore retrieval, replication and any snapshot charges | [Blob Storage](https://azure.microsoft.com/en-us/pricing/details/storage/blobs/) |
| Egress | Assume 1 GB/month; apply the region's eligible allowance and billed transfer tiers | Assume 20 GB/month; apply transfer tiers and include restore or cross-region transfers separately | [Bandwidth](https://azure.microsoft.com/en-us/pricing/details/bandwidth/) |
| Access and registry | Assumes an existing private access path and approved image source. Add any incremental service cost | VPN and public IP for the VPN endpoint if selected, private endpoints and processed data, private DNS, registry tier, image storage and transfer | [VPN Gateway](https://azure.microsoft.com/en-us/pricing/details/vpn-gateway/) · [Private Link](https://azure.microsoft.com/en-us/pricing/details/private-link/) · [Container Registry](https://azure.microsoft.com/en-us/pricing/details/container-registry/) |
| Model provider | $0 with external model calls disabled | Pending a reviewed price entry for the exact admitted provider and model | [PROD-1 #198](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/198) |

The scheduled demo uses a 2 vCPU, 4 GiB B2s for 40 billable hours a month, for example
2 hours on each of 20 days. Its priced capacity and operations subtotal is
**$8.867 ≈ $8.87** (compute $1.664, disks $7.20, optional Key Vault operations $0.003).
Both disks stay provisioned for the whole month. Storage transactions, snapshots and any
applicable mounting charges are outside the subtotal. On the verification date, the E4
and E6 LRS transaction meters were $0.002 per 10,000 operations.
[Managed Disk pricing](https://azure.microsoft.com/en-us/pricing/details/managed-disks/)

Assume a single operator, an existing approved private access path, no paid identity tier
or additional VPN, IP, registry or private endpoint, no incremental monitoring ingestion,
no retained demo backups, and external model calls disabled. The optional Key Vault
line is for secret operations only. Any live IdP rehearsal still has its own acceptance
gates and licensing question. Egress and its allowance are outside the price subtotal.

The B2s is a sizing hypothesis for a single synthetic workload. Before accepting it, fit the OS,
nginx, API, embedding model, SQLCipher index and working files within the VM's 4 GiB of RAM
and both disk limits. Verify startup and one representative upload, indexing, analysis and
report cycle. Record peak memory, disk headroom and sustained CPU so burst credits do not
mask under-sizing. If the workload exceeds the limits, reprice a larger SKU or keep the
demo local. The current evidence is from local Compose.
[Local container prerequisites](operations/local-containers.md)

The always-on demo comparison is **$37.57** on the same assumptions. The
small-team compute, disks and Key Vault subtotal is **$67.51**, or **$79.01** including the
illustrative log line. Add the unquoted lines for a full monthly estimate. A request to stop the
guest alone is insufficient to establish that compute billing stopped. Verify the VM reached the
deallocated state and retain the persistent storage lines.
[Azure compute billing and deallocation](https://learn.microsoft.com/cloud-computing/finops/best-practices/compute)

For model spend, sum authorized calls by purpose and exact model. For each purpose, multiply its
call cap by the reviewed per-call input and output bounds and their respective per-million-token
rates, then divide token costs by one million. Use the enforced stage and ledger limits and the
reviewed exact-input and output-cap contract in [bounded.py](../src/llm/bounded.py). Also apply any
reviewed charges outside those token meters. Leave the production line unpriced until the reviewed
registry entry and approved workload exist. Azure budget alerts notify operators. Enforce caps in
the application, provider account and deployment policy as applicable.

## Verification and decisions

- **Verified against repository evidence:** local container health and smoke configuration,
  non-root images, scoped OIDC with test keys, baseline backup and audit verification routines,
  content-free telemetry, and fail-closed interruption of unfinished investigations on restart.
  Main run [50217758357](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/runs/50217758357) includes SEC-2 and passes DEP-1's two container checks: a scripted investigation,
  and a workspace restore that refuses beside a running API and recovers a deleted workspace.
  See [local containers](operations/local-containers.md), [data classification](governance/data-classification.md)
  and [request budgets](operations/request-budgets.md).
- **Open production gates:** explicit production classification, exact-build encryption and compatibility evidence, legacy plaintext disposition,
  consistent backup and restore, live IdP acceptance, approved retention and resource limits,
  applicable MCP journal restrictions, and bounded model admission.
  Model-readiness claims also need their measured evidence.
- **Owner decisions:** confirm region and data residency, private ingress and admin access, Entra
  tenant and roles, disk key ownership and app-key migration, backup RPO/RTO and audit retention,
  provider and data recipients, initial load limits, and a spending ceiling. Set memory, CPU,
  upload and concurrency limits from an isolated load exercise before admitting confidential work.
- **Not verified in Azure:** SKU availability, performance and encryption configuration, private
  DNS and TLS renewal, live Entra roles/logout/expiry, guest secret injection and rotation,
  private registry deployment, expiry under restore, WORM retention and key recovery, sustained
  load and alert delivery. Public prices are planning inputs. No infrastructure or production
  status follows from the estimate.
