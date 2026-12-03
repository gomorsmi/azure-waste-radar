"""Azure storage inventory: disks, snapshots, AKS clusters, storage accounts,
blob containers, file shares (with usage), lifecycle policies, account capacity.

Collected once per subscription and shared by the storage checks and the
itemized spend report. Read-only ARM calls (plus optional blob-listing on the
storage data plane when --blob-sizes is set).
"""

from __future__ import annotations

import datetime as dt
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from .common import (API, STORAGE_SCOPE, AzureClient, AzureError, NotFound, metric_series,
                     norm_id, parse_resource_id, resource_group_tags)

BLOB_KINDS = {"storagev2", "blobstorage", "blockblobstorage", "storage"}
FILE_KINDS = {"storagev2", "filestorage", "storage"}


@dataclass
class SubscriptionInventory:
    sub_id: str
    sub_name: str = ""
    disks: list[dict] = field(default_factory=list)
    snapshots: list[dict] = field(default_factory=list)
    clusters: list[dict] = field(default_factory=list)
    node_rg_to_cluster: dict[str, str] = field(default_factory=dict)   # lower node RG -> cluster
    rg_tags: dict[str, dict] = field(default_factory=dict)
    accounts: list[dict] = field(default_factory=list)                 # enriched, see below
    errors: list[str] = field(default_factory=list)


def _safe_list(client, path, api, inv: SubscriptionInventory, what: str, **params) -> list[dict]:
    try:
        return list(client.list(path, api, **params))
    except AzureError as exc:
        inv.errors.append(f"{what}: {exc}")
        return []


def collect(client: AzureClient, sub: dict, *, want_accounts: bool = True,
            blob_sizes: bool = False, max_blobs_per_container: int = 200_000,
            verbose: bool = True) -> SubscriptionInventory:
    sid = sub["id"]
    inv = SubscriptionInventory(sid, sub.get("name", ""))
    base = f"/subscriptions/{sid}"

    inv.disks = _safe_list(client, f"{base}/providers/Microsoft.Compute/disks", API["disks"], inv, "disks")
    inv.snapshots = _safe_list(client, f"{base}/providers/Microsoft.Compute/snapshots",
                               API["disks"], inv, "snapshots")
    inv.clusters = _safe_list(client, f"{base}/providers/Microsoft.ContainerService/managedClusters",
                              API["aks"], inv, "aks")
    for c in inv.clusters:
        nrg = (c.get("properties") or {}).get("nodeResourceGroup")
        if nrg:
            inv.node_rg_to_cluster[nrg.lower()] = c["name"]
    inv.rg_tags = resource_group_tags(client, sid)

    if want_accounts:
        accts = _safe_list(client, f"{base}/providers/Microsoft.Storage/storageAccounts",
                           API["storage"], inv, "storageAccounts")
        for a in accts:
            inv.accounts.append(_enrich_account(client, a, inv, blob_sizes, max_blobs_per_container))

    if verbose:
        print(f"[inventory] {sid} ({inv.sub_name}): disks={len(inv.disks)} "
              f"snapshots={len(inv.snapshots)} aks={len(inv.clusters)} "
              f"storage_accounts={len(inv.accounts)}"
              + (f" errors={len(inv.errors)}" if inv.errors else ""))
    return inv


def cluster_for_rg(inv: SubscriptionInventory, rg: str) -> str:
    """AKS cluster owning a node resource group (exact via API, else MC_<rg>_<cluster>_<loc>)."""
    rg_l = (rg or "").lower()
    if rg_l in inv.node_rg_to_cluster:
        return inv.node_rg_to_cluster[rg_l]
    if rg_l.startswith("mc_"):
        parts = rg.split("_")
        if len(parts) >= 4:
            return parts[-2]
    return ""


# ---------------------------------------------------------------- storage accounts

def _enrich_account(client: AzureClient, a: dict, inv: SubscriptionInventory,
                    blob_sizes: bool, max_blobs: int) -> dict:
    aid = a["id"]
    props = a.get("properties") or {}
    kind = (a.get("kind") or "").lower()
    out = {
        "id": aid,
        "id_l": norm_id(aid),
        "name": a["name"],
        "resource_group": parse_resource_id(aid)["resource_group"],
        "location": a.get("location", ""),
        "kind": a.get("kind", ""),
        "sku": (a.get("sku") or {}).get("name", ""),
        "access_tier": props.get("accessTier", ""),
        "tags": a.get("tags") or {},
        "blob_endpoint": (props.get("primaryEndpoints") or {}).get("blob", ""),
        "hns": bool(props.get("isHnsEnabled")),
        "containers": [],
        "shares": [],
        "lifecycle_policy": None,    # True / False / None(unknown)
        "blob_capacity_bytes": None,
        "used_capacity_bytes": None,
        "errors": [],
    }

    if kind in BLOB_KINDS:
        try:
            for c in client.list(f"{aid}/blobServices/default/containers", API["storage"]):
                out["containers"].append({
                    "name": c["name"],
                    "metadata": (c.get("properties") or {}).get("metadata") or {},
                    "bytes": None, "blob_count": None, "bytes_by_tier": {},
                    "version_snapshot_deleted_bytes": None, "partial": False,
                })
        except AzureError as exc:
            out["errors"].append(f"containers: {exc}")
        try:
            pol = client.get(f"{aid}/managementPolicies/default", API["storage"])
            rules = ((pol.get("properties") or {}).get("policy") or {}).get("rules") or []
            out["lifecycle_policy"] = bool([r for r in rules if r.get("enabled", True)])
        except NotFound:
            out["lifecycle_policy"] = False
        except AzureError as exc:
            out["errors"].append(f"managementPolicies: {exc}")
        out["blob_capacity_bytes"] = _latest_metric(client, f"{aid}/blobServices/default",
                                                    "BlobCapacity", out)

    if kind in FILE_KINDS:
        try:
            for s in client.list(f"{aid}/fileServices/default/shares", API["storage"]):
                sp = s.get("properties") or {}
                share = {"name": s["name"], "quota_gib": sp.get("shareQuota"),
                         "access_tier": sp.get("accessTier", ""),
                         "protocol": sp.get("enabledProtocols", "SMB"),
                         "metadata": sp.get("metadata") or {}, "usage_bytes": None}
                try:
                    st = client.get(f"{aid}/fileServices/default/shares/{s['name']}",
                                    API["storage"], **{"$expand": "stats"})
                    share["usage_bytes"] = (st.get("properties") or {}).get("shareUsageBytes")
                except AzureError as exc:
                    out["errors"].append(f"share stats {s['name']}: {exc}")
                out["shares"].append(share)
        except AzureError as exc:
            out["errors"].append(f"shares: {exc}")

    out["used_capacity_bytes"] = _latest_metric(client, aid, "UsedCapacity", out)

    if blob_sizes and out["containers"] and out["blob_endpoint"]:
        for c in out["containers"]:
            try:
                _size_container(client, out["blob_endpoint"], c, max_blobs)
            except AzureError as exc:
                out["errors"].append(f"list blobs {c['name']}: {exc}")
                if exc.status in (401, 403):
                    out["errors"].append("blob sizing needs 'Storage Blob Data Reader' on the account")
                    break

    if out["errors"]:
        inv.errors.extend(f"{a['name']}: {e}" for e in out["errors"])
    return out


def _latest_metric(client: AzureClient, rid: str, metric: str, out: dict) -> float | None:
    """Capacity metrics are hourly; take the most recent average in the last 2 days."""
    try:
        series = metric_series(client, rid, [metric], days=2, aggregation="Average")
    except AzureError as exc:
        out["errors"].append(f"metric {metric}: {exc}")
        return None
    pts = series.get(metric) or []
    return sorted(pts)[-1][1] if pts else None


def _size_container(client: AzureClient, endpoint: str, c: dict, max_blobs: int) -> None:
    """Sum blob sizes in a container via List Blobs (data plane, Entra auth).

    Counts current blobs by access tier, plus bytes held in versions, snapshots and
    soft-deleted blobs (billed, but invisible in the portal's container view).
    """
    url = f"{endpoint.rstrip('/')}/{c['name']}"
    marker, n, total, hidden = None, 0, 0, 0
    tiers: dict[str, int] = {}
    include = "snapshots,versions,deleted"
    while True:
        params = {"restype": "container", "comp": "list", "maxresults": "5000", "include": include}
        if marker:
            params["marker"] = marker
        try:
            r = client.request("GET", url, params=params, scope=STORAGE_SCOPE, raw=True,
                               headers={"x-ms-version": "2021-12-02"})
        except AzureError as exc:
            if exc.status == 400 and include:     # versions not supported on this account type
                include = "snapshots,deleted" if include.startswith("snapshots,versions") else ""
                continue
            raise
        root = ET.fromstring(r.content)
        for b in root.iter("Blob"):
            props = b.find("Properties")
            size = int(props.findtext("Content-Length") or 0) if props is not None else 0
            is_hidden = (b.findtext("Snapshot") or b.findtext("Deleted") == "true"
                         or (b.findtext("VersionId") and b.findtext("IsCurrentVersion") != "true"))
            if is_hidden:
                hidden += size
            else:
                tier = (props.findtext("AccessTier") if props is not None else "") or "Hot(inferred)"
                tiers[tier] = tiers.get(tier, 0) + size
                total += size
            n += 1
        marker = root.findtext("NextMarker")
        if not marker or n >= max_blobs:
            c["partial"] = bool(marker)
            break
    c["bytes"] = total
    c["blob_count"] = n
    c["bytes_by_tier"] = tiers
    c["version_snapshot_deleted_bytes"] = hidden


def disk_age_days(d: dict) -> int | None:
    t = (d.get("properties") or {}).get("timeCreated")
    if not t:
        return None
    return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(t.replace("Z", "+00:00"))).days
