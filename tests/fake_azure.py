"""A simulated Azure subscription + AKS cluster for end-to-end tests (no network)."""

from __future__ import annotations

import datetime as dt
import json
import re

from azure_waste_radar.common import AzureClient, NotFound

SUB = "11111111-2222-3333-4444-555555555555"
S = f"/subscriptions/{SUB}"
NODE_RG = "MC_rg-prod-aks_aks-prod_eastus"
NOW = dt.datetime.now(dt.timezone.utc)


def iso(days_ago: int) -> str:
    return (NOW - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def rid(rg, typ, name):
    return f"{S}/resourceGroups/{rg}/providers/{typ}/{name}"


PG_DISK = rid(NODE_RG, "Microsoft.Compute/disks", "pvc-0a1")
ORPHAN_PVC_DISK = rid(NODE_RG, "Microsoft.Compute/disks", "pvc-0b2")
JUMP_OS = rid("rg-prod-core", "Microsoft.Compute/disks", "jumpbox_OsDisk_1")
OLD_DATA = rid("rg-dev-sandbox", "Microsoft.Compute/disks", "old-data-01")
SNAP = rid("rg-prod-core", "Microsoft.Compute/snapshots", "pre-upgrade-snap")
ACCT_LOGS = rid("rg-prod-core", "Microsoft.Storage/storageAccounts", "stprodlogs")
ACCT_K8S_FILES = rid(NODE_RG, "Microsoft.Storage/storageAccounts", "f7a9c1e2")
ACCT_DEV = rid("rg-dev-data", "Microsoft.Storage/storageAccounts", "stdevdata")
VMSS = rid(NODE_RG, "Microsoft.Compute/virtualMachineScaleSets", "aks-user-12345-vmss")

DISKS = [
    {"id": PG_DISK, "name": "pvc-0a1", "sku": {"name": "Premium_LRS"},
     "tags": {"k8s-azure-created-by": "kubernetes-azure-dd",
              "kubernetes.io-created-for-pvc-name": "data-postgres-0",
              "kubernetes.io-created-for-pvc-namespace": "payments"},
     "properties": {"diskSizeGB": 512, "diskState": "Attached", "tier": "P20", "timeCreated": iso(200)}},
    {"id": ORPHAN_PVC_DISK, "name": "pvc-0b2", "sku": {"name": "StandardSSD_LRS"},
     "tags": {"k8s-azure-created-by": "kubernetes-azure-dd",
              "kubernetes.io-created-for-pvc-name": "scratch-etl",
              "kubernetes.io-created-for-pvc-namespace": "analytics"},
     "properties": {"diskSizeGB": 1024, "diskState": "Unattached", "timeCreated": iso(90)}},
    {"id": JUMP_OS, "name": "jumpbox_OsDisk_1", "sku": {"name": "Premium_LRS"}, "tags": {},
     "properties": {"diskSizeGB": 128, "diskState": "Attached", "osType": "Linux", "timeCreated": iso(400)}},
    {"id": OLD_DATA, "name": "old-data-01", "sku": {"name": "Premium_LRS"},
     "tags": {"TESSELL_SERVICE": "logs"},
     "properties": {"diskSizeGB": 256, "diskState": "Unattached", "timeCreated": iso(300)}},
]
SNAPSHOTS = [
    {"id": SNAP, "name": "pre-upgrade-snap", "sku": {"name": "Standard_LRS"}, "tags": {},
     "properties": {"diskSizeGB": 256, "incremental": False, "timeCreated": iso(120),
                    "creationData": {"sourceResourceId": rid("rg-prod-core", "Microsoft.Compute/disks", "gone")}}},
]
CLUSTERS = [{"id": rid("rg-prod-aks", "Microsoft.ContainerService/managedClusters", "aks-prod"),
             "name": "aks-prod", "tags": {"environment": "production"},
             "properties": {"nodeResourceGroup": NODE_RG, "agentPoolProfiles": [
                 {"name": "system", "mode": "System", "vmSize": "Standard_D4s_v5"},
                 {"name": "user", "mode": "User", "vmSize": "Standard_D8s_v5", "scaleSetPriority": "Regular"}]}}]
ACCOUNTS = [
    {"id": ACCT_LOGS, "name": "stprodlogs", "kind": "StorageV2", "sku": {"name": "Standard_GRS"},
     "location": "eastus", "tags": {},
     "properties": {"accessTier": "Hot", "primaryEndpoints": {"blob": "https://stprodlogs.blob.core.windows.net/"}}},
    {"id": ACCT_K8S_FILES, "name": "f7a9c1e2", "kind": "StorageV2", "sku": {"name": "Standard_LRS"},
     "location": "eastus", "tags": {"k8s-azure-created-by": "azure"},
     "properties": {"accessTier": "Hot", "primaryEndpoints": {"blob": "https://f7a9c1e2.blob.core.windows.net/"}}},
    {"id": ACCT_DEV, "name": "stdevdata", "kind": "StorageV2", "sku": {"name": "Standard_LRS"},
     "location": "eastus", "tags": {"env": "dev"},
     "properties": {"accessTier": "Hot", "primaryEndpoints": {"blob": "https://stdevdata.blob.core.windows.net/"}}},
]
CONTAINERS = {
    "stprodlogs": ["app-logs", "db-backups", "pvc-5e6f"],   # pvc-5e6f is a blob-CSI PVC
    "f7a9c1e2": [],
    "stdevdata": ["raw"],
}
SHARES = {"stprodlogs": [], "f7a9c1e2": [("pvc-3c4d", 100, 40 * 2**30)], "stdevdata": []}
BLOB_SIZES = {  # container -> list of (size, tier, hidden)
    "app-logs": [(600 * 2**30, "Hot", False)] * 1,
    "db-backups": [(300 * 2**30, "Cool", False), (100 * 2**30, "Cool", True)],
    "pvc-5e6f": [(50 * 2**30, "Hot", False)],
    "raw": [(10 * 2**30, "Hot", False)],
}
LIFECYCLE = {"stprodlogs": False, "f7a9c1e2": False, "stdevdata": True}

COST_ROWS = [  # [cost, resourceId(lower), subcategory, currency]
    [73.22, PG_DISK.lower(), "Premium SSD Managed Disks", "USD"],
    [76.80, ORPHAN_PVC_DISK.lower(), "Standard SSD Managed Disks", "USD"],
    [19.71, JUMP_OS.lower(), "Premium SSD Managed Disks", "USD"],
    [38.01, OLD_DATA.lower(), "Premium SSD Managed Disks", "USD"],
    [12.80, SNAP.lower(), "Standard HDD Managed Disks", "USD"],
    [420.00, ACCT_LOGS.lower(), "General Block Blob v2", "USD"],
    [8.10, ACCT_LOGS.lower(), "Tables", "USD"],
    [6.00, ACCT_K8S_FILES.lower(), "Files v2", "USD"],
    [2.50, ACCT_DEV.lower(), "General Block Blob v2", "USD"],
    [55.00, VMSS.lower(), "Premium SSD Managed Disks", "USD"],
    [9.99, rid("rg-prod-core", "Microsoft.Compute/disks", "deleted-last-week").lower(),
     "Premium SSD Managed Disks", "USD"],
]


class _Resp:
    def __init__(self, content: bytes):
        self.content = content


class FakeAzure(AzureClient):
    def __init__(self, cost_status: int | None = None):  # no credential, no network
        self.cost_status = cost_status
        self.calls: list[str] = []

    def request(self, method, url, *, params=None, json_body=None, scope=None, headers=None,
                raw=False, retries=6):
        params = params or {}
        path = url.replace("https://management.azure.com", "")
        self.calls.append(f"{method} {path}")
        low = path.lower()

        if low == "/subscriptions":
            return {"value": [{"subscriptionId": SUB, "displayName": "contoso-prod", "state": "Enabled"}]}
        if low.endswith("/resourcegroups"):
            return {"value": [{"name": "rg-prod-core", "tags": {"environment": "prod"}},
                              {"name": "rg-dev-sandbox", "tags": {}},
                              {"name": "rg-dev-data", "tags": {}},
                              {"name": NODE_RG, "tags": {}}]}
        if low.endswith("microsoft.compute/disks"):
            return {"value": DISKS}
        if low.endswith("microsoft.compute/snapshots"):
            return {"value": SNAPSHOTS}
        if low.endswith("microsoft.containerservice/managedclusters"):
            return {"value": CLUSTERS}
        if low.endswith("microsoft.storage/storageaccounts"):
            return {"value": ACCOUNTS}
        if low.endswith("microsoft.compute/virtualmachines"):
            return {"value": []}
        if low.endswith("microsoft.compute/virtualmachinescalesets"):
            return {"value": [{"id": VMSS, "name": "aks-user-12345-vmss",
                               "sku": {"name": "Standard_D8s_v5", "capacity": 3},
                               "tags": {"aks-managed-poolName": "user"}, "properties": {}}]}
        if "/providers/microsoft.insights/metrics" in low:
            return self._metrics(low, params)
        m = re.search(r"storageaccounts/([^/]+)/blobservices/default/containers$", low)
        if m:
            return {"value": [{"name": c, "properties": {}} for c in CONTAINERS[m.group(1)]]}
        m = re.search(r"storageaccounts/([^/]+)/managementpolicies/default$", low)
        if m:
            if LIFECYCLE[m.group(1)]:
                return {"properties": {"policy": {"rules": [{"name": "cool-30", "enabled": True}]}}}
            raise NotFound(404, url, "")
        m = re.search(r"storageaccounts/([^/]+)/fileservices/default/shares(?:/([^/]+))?$", low)
        if m:
            acct, share = m.group(1), m.group(2)
            if share:
                q, use = next((q, u) for n, q, u in SHARES[acct] if n == share)
                return {"properties": {"shareQuota": q, "shareUsageBytes": use}}
            return {"value": [{"name": n, "properties": {"shareQuota": q}} for n, q, _ in SHARES[acct]]}
        if "microsoft.costmanagement/query" in low:
            if self.cost_status:
                from azure_waste_radar.common import AzureError
                raise AzureError(self.cost_status, url, "AuthorizationFailed")
            return self._cost(json_body)
        m = re.match(r"https://([a-z0-9]+)\.blob\.core\.windows\.net/([^/?]+)", url)
        if m:
            return _Resp(self._blob_xml(m.group(2)).encode())
        raise AssertionError(f"unexpected call {method} {url}")

    def _metrics(self, low, params):
        names = params["metricnames"].split(",")
        out = []
        for n in names:
            v = 0.0
            if "pvc-0a1" in low and "Operations" in n:
                v = 400.0        # postgres disk: modest IOPS -> PremiumV2 baseline
            elif "pvc-0a1" in low and "Bytes" in n:
                v = 30e6
            elif "jumpbox" in low:
                v = 5.0
            elif n == "BlobCapacity":
                v = 123 * 2**30
            elif n == "UsedCapacity":
                v = 200 * 2**30
            elif n == "Percentage CPU":
                v = 4.0
            data = [{"timeStamp": (NOW - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     params["aggregation"].lower(): v} for h in range(48)]
            out.append({"name": {"value": n}, "timeseries": [{"data": data}]})
        return {"value": out}

    def _cost(self, body):
        grouping = [g["name"] for g in body["dataset"]["grouping"]]
        metric = body["dataset"]["aggregation"]["totalCost"]["name"]
        if grouping == ["ServiceName"]:
            cols = [{"name": metric}, {"name": "UsageDate"}, {"name": "ServiceName"}, {"name": "Currency"}]
            rows = [[30.0, 20261101, "Storage", "USD"], [100.0, 20261101, "Virtual Machines", "USD"],
                    [31.0, 20261102, "Storage", "USD"]]
            return {"properties": {"columns": cols, "rows": rows}}
        cols = [{"name": metric}, {"name": "ResourceId"}, {"name": "MeterSubCategory"}, {"name": "Currency"}]
        return {"properties": {"columns": cols, "rows": [list(r) for r in COST_ROWS]}}

    def _blob_xml(self, container):
        blobs = []
        for i, (size, tier, hidden) in enumerate(BLOB_SIZES.get(container, [])):
            extra = "<Deleted>true</Deleted>" if hidden else ""
            blobs.append(f"<Blob><Name>b{i}</Name>{extra}<Properties><Content-Length>{size}</Content-Length>"
                         f"<AccessTier>{tier}</AccessTier></Properties></Blob>")
        return f"<EnumerationResults><Blobs>{''.join(blobs)}</Blobs><NextMarker/></EnumerationResults>"


# ---------------------------------------------------------------- kubectl

def _pv(name, claim_ns, claim, driver, handle, attrs=None, phase="Bound", cap="512Gi", reclaim="Delete"):
    return {"metadata": {"name": name},
            "spec": {"csi": {"driver": driver, "volumeHandle": handle, "volumeAttributes": attrs or {}},
                     "capacity": {"storage": cap}, "persistentVolumeReclaimPolicy": reclaim,
                     "storageClassName": "managed-csi",
                     "claimRef": {"namespace": claim_ns, "name": claim}},
            "status": {"phase": phase}}


def _pvc(ns, name, pv, sc="managed-csi-premium", size="512Gi"):
    return {"metadata": {"namespace": ns, "name": name},
            "spec": {"volumeName": pv, "storageClassName": sc, "resources": {"requests": {"storage": size}}},
            "status": {"phase": "Bound"}}


def _pod(ns, name, owner_kind, owner, claims):
    return {"metadata": {"namespace": ns, "name": name,
                         "ownerReferences": [{"kind": owner_kind, "name": owner, "controller": True}]},
            "spec": {"volumes": [{"name": c, "persistentVolumeClaim": {"claimName": c}} for c in claims]},
            "status": {"phase": "Running"}}


KUBE = {
    "pv": [
        _pv("pv-pg", "payments", "data-postgres-0", "disk.csi.azure.com", PG_DISK),
        _pv("pv-etl", "analytics", "scratch-etl", "disk.csi.azure.com", ORPHAN_PVC_DISK,
            phase="Released", cap="1Ti", reclaim="Retain"),
        _pv("pv-files", "web", "uploads", "file.csi.azure.com",
            f"{NODE_RG}#f7a9c1e2#pvc-3c4d###web", cap="100Gi"),
        _pv("pv-blob", "ml", "datasets", "blob.csi.azure.com",
            "rg-prod-core#stprodlogs#pvc-5e6f##ml", {"containerName": "pvc-5e6f"}, cap="1Ti"),
    ],
    "pvc": [
        _pvc("payments", "data-postgres-0", "pv-pg"),
        _pvc("web", "uploads", "pv-files", sc="azurefile-csi", size="100Gi"),
        _pvc("ml", "datasets", "pv-blob", sc="azureblob-fuse", size="1Ti"),
    ],
    "pods": [
        _pod("payments", "postgres-0", "StatefulSet", "postgres", ["data-postgres-0"]),
        _pod("web", "frontend-7d9-abc", "ReplicaSet", "frontend-7d9", ["uploads"]),
        _pod("web", "frontend-7d9-def", "ReplicaSet", "frontend-7d9", ["uploads"]),
    ],
    "replicasets": [{"metadata": {"namespace": "web", "name": "frontend-7d9",
                                  "ownerReferences": [{"kind": "Deployment", "name": "frontend",
                                                       "controller": True}]}}],
    "jobs": [],
    "namespaces": [{"metadata": {"name": "payments", "labels": {"environment": "prod"}}},
                   {"metadata": {"name": "web", "labels": {}}},
                   {"metadata": {"name": "ml", "labels": {"env": "staging"}}},
                   {"metadata": {"name": "analytics", "labels": {}}}],
    "nodes": [{"metadata": {"name": "aks-user-0"}}],
}
STATS = {"pods": [{"volume": [
    {"name": "data", "usedBytes": 60 * 2**30, "capacityBytes": 512 * 2**30,
     "pvcRef": {"name": "data-postgres-0", "namespace": "payments"}}]}]}


def fake_kubectl(context, args, timeout=180):
    if args[:2] == ["get", "--raw"]:
        return STATS
    kind = args[1]
    return {"items": KUBE[kind]}
