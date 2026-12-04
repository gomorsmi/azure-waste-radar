# azure-waste-radar

[![tests](https://github.com/gomorsmi/azure-waste-radar/actions/workflows/tests.yml/badge.svg)](https://github.com/gomorsmi/azure-waste-radar/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/azure-waste-radar)](https://pypi.org/project/azure-waste-radar/)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/gomorsmi/azure-waste-radar/blob/main/LICENSE)

**Find where your Azure storage money goes, down to the Kubernetes workload, and what you can cut.**

One command scans your subscriptions and itemizes every billable storage item (AKS PVCs,
blob containers, file shares, disks, snapshots), broken down by environment, storage
account, namespace and Deployment / StatefulSet. It also flags the waste:

- **Unattached disks** and **released PVs** still billing after their workload is gone
- **Orphaned or old snapshots**, and full snapshots that should be incremental
- **Over-provisioned and unmounted PVCs**
- **Premium SSD disks** that fit Premium SSD v2 or Standard SSD
- **Storage accounts with no lifecycle policy**, hot-tier data that never moves, and hidden bytes in versions and soft-deleted blobs
- **VMs and AKS node pools** that could move to Spot or Arm (Cobalt / Ampere), are low-CPU or previous-generation, or sit idle on a daily schedule

![Storage spend report](https://raw.githubusercontent.com/gomorsmi/azure-waste-radar/main/docs/report.png)
<sub>The HTML report (`storage_report.html`), shown on the sample data from the test suite.</sub>

> **Read-only.** azure-waste-radar never creates, changes or deletes anything. The core scans need
> **Reader**, plus **Cost Management Reader** for cost data. See [Permissions](#permissions) below.

Detection uses ARM, Azure Monitor (free platform metrics), Cost Management and,
optionally, `kubectl`. Tags are used **only to scope remediation**. Untagged resources
are flagged `NEEDS_CLASSIFICATION` instead of being excluded. It is the Azure
counterpart of `aws-waste-radar`.

## Install

Requires Python 3.10+.

```bash
pip install azure-waste-radar
# or, as an isolated CLI tool:
pipx install azure-waste-radar
uv tool install azure-waste-radar
```

To run the latest unreleased code: `pip install git+https://github.com/gomorsmi/azure-waste-radar.git`

This installs the `azure-waste-radar` command.

Authentication uses `DefaultAzureCredential`: `az login`, a service principal in
`AZURE_CLIENT_ID` / `AZURE_TENANT_ID` / `AZURE_CLIENT_SECRET`, a managed identity, or
workload identity. The `az` CLI does not have to be on PATH unless you sign in with it.

## Usage

```bash
# The storage spend report, joined to two AKS clusters, with per-container split
azure-waste-radar --storage-spend --blob-sizes \
    --kube-context aks-prod --kube-context aks-dev

# Everything, every subscription the identity can see
azure-waste-radar --all --kube-all-contexts

# Category / per-check flags (mix freely), scoped to subscriptions
azure-waste-radar --storage --subscription prod-sub --subscription 0000-...-id
azure-waste-radar --pvc --unattached --kube-context aks-prod
azure-waste-radar --spot --arm --low-cpu --json
```

| Flag | Category | Output files |
|---|---|---|
| `--storage-spend` | spend | `storage_spend_items` + `storage_spend_by_{group,category,environment,env_group,storage_account,namespace,workload}` + **`storage_report.html`** |
| `--snapshots` | storage | `storage_snapshots` |
| `--premium-v2` | storage | `storage_premium_v2` |
| `--pvc` | storage | `storage_k8s_pvc_volumes` |
| `--unattached` | storage | `storage_unattached_disks` |
| `--blob-lifecycle` | storage | `storage_blob_lifecycle` |
| `--spot` `--arm` `--low-cpu` `--prev-gen` `--schedule` | compute | `vm_inventory`, `vm_findings`, `vm_<check>_candidates` |
| `--billing` | billing | `billing_daily`, `billing_by_service` |

Each result set is written as both `.csv` and `.json`, together with `summary.json`
and a consolidated `findings.csv` / `findings.json` that uses the same long format
as aws-waste-radar.

## The storage spend report

Every row in `storage_spend_items.csv` is one billable storage item:

| group | category | what it is | cost basis |
|---|---|---|---|
| PVC | `PVC_DISK` | Azure Disk behind a PVC (Disk CSI tags or PV `volumeHandle`) | exact |
| PVC | `PVC_FILE` | Azure Files share behind a PVC (`file.csi.azure.com`) | share of the account's Files cost |
| PVC | `PVC_BLOB` | Blob container behind a PVC (`blob.csi.azure.com`) | share of the account's Blob cost |
| Blob | `BLOB_CONTAINER` | Any other container | split by bytes (`--blob-sizes`) |
| Blob | `ACCOUNT_BLOB` | Account blob cost not split, because `--blob-sizes` was not set | account total |
| Files | `FILE_SHARE` | Any other file share | split by used bytes (standard) or provisioned quota (premium) |
| Other | `AKS_NODE_DISK`, `VM_OS_DISK`, `VM_DATA_DISK`, `UNATTACHED_DISK`, `SNAPSHOT`, `TABLES`, `QUEUES`, `ACCOUNT_OTHER`, `DELETED_*`, `NETAPP`, `UNATTRIBUTED` | | exact |

Columns: `environment` (+ `env_source`), `subscription`, `resource_group`,
`storage_account`, `container_or_share`, `cluster`, `namespace`, `pvc`, `workload`,
`storage_class`, `sku`, `size_gib`, `used_gib`, `cost` (window), `monthly_run_rate`,
`cost_basis`, `meters`, `findings`, `scope`.

**Environment** is resolved in this order, and `env_source` records which rule won:
namespace label → resource tag → storage-account tag → namespace name → AKS cluster
tag → resource-group tag → container/share/account/disk name → resource-group name →
cluster name → subscription name. Tag and label keys come from `--env-tag-keys`
(default `environment,env,stage,app-environment`). Names are matched for
prod / staging / qa / dev / sandbox tokens.

**Workload**: each pod's PVC mounts are followed up the owner chain
(Pod → ReplicaSet → Deployment, Pod → StatefulSet, Pod → Job → CronJob). When
`get nodes/proxy` is allowed, kubelet `stats/summary` supplies the **used** bytes per
PVC, which the Azure APIs cannot see.

Findings that appear in the report:
- `PVC_UNMOUNTED`: no running pod mounts the PVC.
- `PV_RELEASED`: the claim was deleted and the volume was retained, so it is still billed.
- `PVC_OVERPROVISIONED`: under 20% used on a volume of at least 32 GiB.
- `UNATTACHED`, `ORPHANED`, `FULL_SNAPSHOT`.
- `NO_LIFECYCLE_POLICY` and `HOT_TIER_NO_LIFECYCLE`.
- `HIDDEN_BYTES`: versions, snapshots and soft-deleted blobs that are billed but not shown.
- `PREMIUM_SHARE_OVERPROVISIONED`.

> Azure bills a storage account as **one** resource. Container and share costs are
> therefore an allocation of the account's Blob or Files meters, proportional to bytes.
> Transactions and egress are spread the same way. Disks and snapshots are billed per
> resource, so their costs are exact. The `cost_basis` column says which applies to each row.

## What the storage checks detect

| Check | Finding | Signal |
|---|---|---|
| `--snapshots` | `OLDER_THAN_ND`, `ORPHANED`, `FULL_SNAPSHOT` | `timeCreated`, source disk missing, `incremental=false` |
| `--premium-v2` | Premium SSD v1 / Ultra → `PremiumV2_LRS` or `StandardSSD_LRS` | peak Composite Disk IOPS/MBps over the lookback vs v2 limits (80k IOPS / 1,200 MB/s; 3k / 125 free) |
| `--pvc` | PVC disks plus in-cluster file/blob PVCs, with workload, usage and findings | Disk CSI tags `kubernetes.io-created-for-pvc-*`, PV `volumeHandle` |
| `--unattached` | `diskState == Unattached` | disk state |
| `--blob-lifecycle` | `NO_LIFECYCLE_POLICY` | `managementPolicies/default` missing (the AWS DLM-missing analogue) |

## Compute checks

| Check | Finding |
|---|---|
| `--spot` | AKS **User** node pools and fleet-managed VMSS still on Regular priority |
| `--arm` | `Dsv5` → `Dpsv6`, `Edsv5` → `Epdsv6`, `Bms` → `Bpsv2` (Cobalt / Ampere) |
| `--low-cpu` | `Percentage CPU` average < 10% and peak < 40% |
| `--prev-gen` | A / Basic / v1–v3 D/E/F / DS / G / old NV |
| `--schedule` | daily busy/idle pattern of 6 or more idle hours (VMs and plain VMSS; AKS pools are left to the cluster autoscaler) |

## Permissions

All roles are read-only and scoped to each subscription:

| Need | Role |
|---|---|
| Inventory, metrics, lifecycle policies, share stats | **Reader** (includes `Microsoft.Insights/metrics/read`) |
| Cost data (`--storage-spend`, `--billing`) | **Cost Management Reader** |
| `--blob-sizes` (list blobs) | **Storage Blob Data Reader** on the accounts |
| Kubernetes join | `get/list` on pv, pvc, pods, replicasets, jobs, namespaces, nodes; `get nodes/proxy` for usage. On AKS with Azure RBAC, **Azure Kubernetes Service RBAC Reader** plus a ClusterRole for `nodes/proxy` |

If the identity lacks Cost Management access, the report still lists every item with
its size, and `cost` is 0. The run also records which subscriptions had no cost data.

## Development

```bash
git clone https://github.com/gomorsmi/azure-waste-radar.git
cd azure-waste-radar
pip install -e ".[test]"
pytest
```

The tests run against a fake Azure API and a fake `kubectl`, so they need no
credentials. CI runs them on Python 3.10–3.14 for every push and pull request.

## License

MIT
