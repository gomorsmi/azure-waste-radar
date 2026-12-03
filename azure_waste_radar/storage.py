"""Storage waste findings (Azure equivalents of aws-waste-radar's storage checks).

  --snapshots       snapshot age pile-up, orphans (source disk gone), full (non-incremental) copies
  --premium-v2      Premium SSD v1 / Ultra disks whose measured peak IOPS/MBps fit Premium SSD v2
                    or Standard SSD (the io1/io2 -> gp3 analogue), from free Azure Monitor metrics
  --pvc             AKS PVC-backed managed disks (Azure Disk CSI tags), joined to the in-cluster
                    PVC / workload / usage when a kube context is available
  --unattached      managed disks in state Unattached
  --blob-lifecycle  storage accounts with blob data and no lifecycle-management policy
                    (the DLM-missing analogue: nothing tiers or expires data)
"""

from __future__ import annotations

import datetime as dt

from .common import (AzureError, classify_scope, metric_series, norm_id, parse_resource_id, peak,
                     tag_get, write_outputs)
from .inventory import SubscriptionInventory, cluster_for_rg
from .k8s import PvcInfo, backing_key_disk

STORAGE_CHECKS = {"snapshots", "premium-v2", "pvc", "unattached", "blob-lifecycle"}

# Premium SSD v2: 3,000 IOPS / 125 MB/s included, up to 80,000 IOPS / 1,200 MB/s per disk.
V2_MAX_IOPS, V2_MAX_MBS = 80_000, 1_200
V2_FREE_IOPS, V2_FREE_MBS = 3_000, 125
# Standard SSD is a fit when the disk barely moves.
STD_SSD_MAX_IOPS, STD_SSD_MAX_MBS = 500, 60

PVC_TAGS = ("kubernetes.io-created-for-pvc-name", "kubernetes.io/created-for/pvc/name")
PVC_NS_TAGS = ("kubernetes.io-created-for-pvc-namespace", "kubernetes.io/created-for/pvc/namespace")
PV_TAGS = ("kubernetes.io-created-for-pv-name", "kubernetes.io/created-for/pv/name")
OVERPROVISIONED_USED_PCT = 20.0
OVERPROVISIONED_MIN_GIB = 32

DISK_METRICS = ["Composite Disk Read Operations/sec", "Composite Disk Write Operations/sec",
                "Composite Disk Read Bytes/sec", "Composite Disk Write Bytes/sec"]


def is_pvc_disk(d: dict) -> bool:
    return bool(tag_get(d.get("tags"), *PVC_TAGS)) or (
        tag_get(d.get("tags"), "k8s-azure-created-by") == "kubernetes-azure-dd")


def pvc_findings(info: PvcInfo | None, disk_state: str = "") -> list[str]:
    """Waste signals that need the in-cluster view."""
    out = []
    if info is None:
        return out
    if info.phase == "(claim deleted)" or info.pv_phase == "Released":
        out.append("PV_RELEASED(claim deleted, volume retained)")
    elif not info.workloads:
        out.append("PVC_UNMOUNTED(no running pod)")
    if info.used_bytes is not None and info.capacity_bytes:
        pct = 100 * info.used_bytes / info.capacity_bytes
        if pct < OVERPROVISIONED_USED_PCT and info.capacity_bytes / 2**30 >= OVERPROVISIONED_MIN_GIB:
            out.append(f"PVC_OVERPROVISIONED(used {pct:.0f}%)")
    return out


def scan_storage(client, invs: list[SubscriptionInventory], pvc_index: dict[str, PvcInfo],
                 output_dir: str, snapshot_age_days: int, lookback_days: int, scope_prefix: str,
                 checks: set | None = None, verbose: bool = True) -> dict:
    checks = checks or STORAGE_CHECKS
    summary: dict = {}
    now = dt.datetime.now(dt.timezone.utc)

    # ---- 1. snapshots ----
    if "snapshots" in checks:
        rows, total = [], 0
        for inv in invs:
            live = {norm_id(d["id"]) for d in inv.disks}
            for s in inv.snapshots:
                total += 1
                p = s.get("properties") or {}
                created = dt.datetime.fromisoformat(p["timeCreated"].replace("Z", "+00:00")) \
                    if p.get("timeCreated") else now
                age = (now - created).days
                src = (p.get("creationData") or {}).get("sourceResourceId", "")
                orphaned = bool(src) and "/disks/" in src.lower() and norm_id(src) not in live
                incremental = bool(p.get("incremental"))
                flags = []
                if orphaned:
                    flags.append("ORPHANED")
                if age > snapshot_age_days:
                    flags.append(f"OLDER_THAN_{snapshot_age_days}D")
                if not incremental:
                    flags.append("FULL_SNAPSHOT(use incremental)")
                if not flags:
                    continue
                rows.append({
                    "snapshot_id": s["id"], "name": s["name"], "subscription": inv.sub_id,
                    "resource_group": parse_resource_id(s["id"])["resource_group"],
                    "source_disk": parse_resource_id(src)["name"] if src else "",
                    "size_gib": p.get("diskSizeGB", ""), "age_days": age,
                    "incremental": incremental, "orphaned": orphaned,
                    "sku": (s.get("sku") or {}).get("name", ""),
                    "finding": "; ".join(flags), "scope": classify_scope(s.get("tags"), scope_prefix),
                })
        summary["snapshots_total"] = total
        summary["snapshots_flagged"] = write_outputs(
            output_dir, "storage_snapshots", rows,
            ["snapshot_id", "name", "subscription", "resource_group", "source_disk", "size_gib",
             "age_days", "incremental", "orphaned", "sku", "finding", "scope"])

    # ---- 2. Premium v1 / Ultra -> Premium SSD v2 / Standard SSD ----
    if "premium-v2" in checks:
        rows = []
        for inv in invs:
            for d in inv.disks:
                sku = (d.get("sku") or {}).get("name", "")
                if not (sku.startswith("Premium_") or sku.startswith("UltraSSD")):
                    continue
                p = d.get("properties") or {}
                try:
                    m = metric_series(client, d["id"], DISK_METRICS, days=lookback_days)
                except AzureError as exc:
                    m = {}
                    inv.errors.append(f"metrics {d['name']}: {exc}")
                r_iops, w_iops = peak(m.get(DISK_METRICS[0])), peak(m.get(DISK_METRICS[1]))
                r_bps, w_bps = peak(m.get(DISK_METRICS[2])), peak(m.get(DISK_METRICS[3]))
                no_data = r_iops is None and w_iops is None
                piops = (r_iops or 0) + (w_iops or 0)
                pmbs = ((r_bps or 0) + (w_bps or 0)) / 1_000_000
                is_os = bool(p.get("osType"))
                target, note = "", ""
                if no_data:
                    note = "no metrics (unattached or idle): see --unattached"
                elif piops <= STD_SSD_MAX_IOPS and pmbs <= STD_SSD_MAX_MBS:
                    target = "StandardSSD_LRS"
                elif not is_os and piops <= V2_MAX_IOPS and pmbs <= V2_MAX_MBS:
                    target = "PremiumV2_LRS"
                    note = ("fits the free 3000 IOPS / 125 MB/s baseline"
                            if piops <= V2_FREE_IOPS and pmbs <= V2_FREE_MBS
                            else "provision IOPS/MBps to observed peak + headroom")
                if is_os and not target and not no_data:
                    note = "OS disk: Premium SSD v2 not supported as OS disk"
                if target == "PremiumV2_LRS":
                    note += "; v2 requires a zonal disk and no host caching"
                rows.append({
                    "disk_id": d["id"], "name": d["name"], "subscription": inv.sub_id,
                    "resource_group": parse_resource_id(d["id"])["resource_group"],
                    "sku": sku, "size_gib": p.get("diskSizeGB", ""), "tier": p.get("tier", ""),
                    "provisioned_iops": p.get("diskIOPSReadWrite", ""),
                    "provisioned_mbps": p.get("diskMBpsReadWrite", ""),
                    "peak_iops_observed": "" if no_data else round(piops, 1),
                    "peak_mbps_observed": "" if no_data else round(pmbs, 1),
                    "os_disk": is_os, "pvc": tag_get(d.get("tags"), *PVC_TAGS),
                    "recommended_sku": target, "note": note,
                    "scope": classify_scope(d.get("tags"), scope_prefix),
                })
        summary["premium_disks_audited"] = write_outputs(
            output_dir, "storage_premium_v2", rows,
            ["disk_id", "name", "subscription", "resource_group", "sku", "size_gib", "tier",
             "provisioned_iops", "provisioned_mbps", "peak_iops_observed", "peak_mbps_observed",
             "os_disk", "pvc", "recommended_sku", "note", "scope"])
        summary["premium_v2_eligible"] = sum(1 for r in rows if r["recommended_sku"] == "PremiumV2_LRS")
        summary["standard_ssd_eligible"] = sum(1 for r in rows if r["recommended_sku"] == "StandardSSD_LRS")

    # ---- 3. PVC-backed disks + in-cluster join ----
    if "pvc" in checks:
        rows = []
        seen = set()
        for inv in invs:
            for d in inv.disks:
                info = pvc_index.get(backing_key_disk(d["id"]))
                if not (is_pvc_disk(d) or info):
                    continue
                seen.add(backing_key_disk(d["id"]))
                p, tags = d.get("properties") or {}, d.get("tags") or {}
                rg = parse_resource_id(d["id"])["resource_group"]
                findings = pvc_findings(info)
                sku = (d.get("sku") or {}).get("name", "")
                if sku.startswith("Premium_"):
                    findings.append("PVC_PREMIUM_V1(see storage_premium_v2)")
                if p.get("diskState") == "Unattached" and info and info.workloads:
                    findings.append("ATTACH_PENDING")
                rows.append(_pvc_row(d["id"], d["name"], "disk", inv.sub_id, rg, sku,
                                     p.get("diskSizeGB"), p.get("diskState", ""), tags,
                                     info, cluster_for_rg(inv, rg), findings, scope_prefix))
        # file/blob PVCs, plus disk PVs seen in-cluster whose disk isn't in a scanned subscription
        for key, info in pvc_index.items():
            if key in seen or info.backing_kind not in ("disk", "file", "blob"):
                continue
            rows.append(_pvc_row(key.split(":", 1)[1], info.pvc, info.backing_kind, "", "", "",
                                     info.requested_gib, "", {}, info, info.cluster,
                                     pvc_findings(info), scope_prefix))
        summary["pvc_volumes"] = write_outputs(
            output_dir, "storage_k8s_pvc_volumes", rows,
            ["volume_id", "name", "backing", "subscription", "resource_group", "sku", "size_gib",
             "disk_state", "cluster", "namespace", "pvc", "storage_class", "workloads",
             "used_gib", "used_pct", "findings", "scope", "note"])
        summary["pvc_unmounted"] = sum(1 for r in rows if "PVC_UNMOUNTED" in r["findings"])
        summary["pv_released"] = sum(1 for r in rows if "PV_RELEASED" in r["findings"])
        summary["pvc_overprovisioned"] = sum(1 for r in rows if "PVC_OVERPROVISIONED" in r["findings"])

    # ---- 4. unattached disks ----
    if "unattached" in checks:
        rows = []
        for inv in invs:
            for d in inv.disks:
                p = d.get("properties") or {}
                if p.get("diskState") != "Unattached":
                    continue
                rows.append({
                    "disk_id": d["id"], "name": d["name"], "subscription": inv.sub_id,
                    "resource_group": parse_resource_id(d["id"])["resource_group"],
                    "sku": (d.get("sku") or {}).get("name", ""), "size_gib": p.get("diskSizeGB", ""),
                    "created": p.get("timeCreated", ""),
                    "last_ownership_update": p.get("lastOwnershipUpdateTime", ""),
                    "pvc": tag_get(d.get("tags"), *PVC_TAGS),
                    "namespace": tag_get(d.get("tags"), *PVC_NS_TAGS),
                    "scope": classify_scope(d.get("tags"), scope_prefix),
                })
        summary["unattached_disks"] = write_outputs(
            output_dir, "storage_unattached_disks", rows,
            ["disk_id", "name", "subscription", "resource_group", "sku", "size_gib", "created",
             "last_ownership_update", "pvc", "namespace", "scope"])

    # ---- 5. blob lifecycle policy presence ----
    if "blob-lifecycle" in checks:
        rows = []
        for inv in invs:
            for a in inv.accounts:
                if not a["containers"] or a["lifecycle_policy"] is True:
                    continue
                rows.append({
                    "account_id": a["id"], "name": a["name"], "subscription": inv.sub_id,
                    "resource_group": a["resource_group"], "kind": a["kind"], "sku": a["sku"],
                    "default_access_tier": a["access_tier"], "containers": len(a["containers"]),
                    "blob_gib": "" if a["blob_capacity_bytes"] is None
                    else round(a["blob_capacity_bytes"] / 2**30, 2),
                    "finding": "NO_LIFECYCLE_POLICY" if a["lifecycle_policy"] is False
                    else "LIFECYCLE_POLICY_UNKNOWN(no permission)",
                    "scope": classify_scope(a["tags"], scope_prefix),
                })
        summary["accounts_without_lifecycle"] = write_outputs(
            output_dir, "storage_blob_lifecycle", rows,
            ["account_id", "name", "subscription", "resource_group", "kind", "sku",
             "default_access_tier", "containers", "blob_gib", "finding", "scope"])

    if verbose:
        print(f"[storage] checks={sorted(checks)} " + " | ".join(f"{k}: {v}" for k, v in summary.items()))
    return summary


def _pvc_row(vid, name, backing, sub, rg, sku, size, state, tags, info: PvcInfo | None,
             cluster, findings, scope_prefix) -> dict:
    used_gib = used_pct = ""
    if info and info.used_bytes is not None:
        used_gib = round(info.used_bytes / 2**30, 2)
        if info.capacity_bytes:
            used_pct = round(100 * info.used_bytes / info.capacity_bytes, 1)
    return {
        "volume_id": vid, "name": name, "backing": backing, "subscription": sub,
        "resource_group": rg, "sku": sku, "size_gib": size if size is not None else "",
        "disk_state": state,
        "cluster": (info.cluster if info else "") or cluster,
        "namespace": (info.namespace if info else "") or tag_get(tags, *PVC_NS_TAGS),
        "pvc": (info.pvc if info else "") or tag_get(tags, *PVC_TAGS),
        "storage_class": info.storage_class if info else "",
        "workloads": ", ".join(info.workloads) if info else "",
        "used_gib": used_gib, "used_pct": used_pct,
        "findings": "; ".join(findings),
        "scope": classify_scope(tags, scope_prefix),
        "note": "" if info else "no kube context for this cluster: workload/usage unknown "
                                "(pass --kube-context)",
    }
