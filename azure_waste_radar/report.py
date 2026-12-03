"""Itemized storage spend report.

Joins three sources:
  1. Cost Management actual cost per ResourceId x MeterSubCategory (the dollars)
  2. ARM inventory: disks, snapshots, storage accounts -> containers / shares (the things)
  3. kubectl: PV -> PVC -> namespace -> Deployment/StatefulSet, plus used bytes (the owners)

Azure bills a storage account as one resource, so container / share cost is an
*allocation*: the account's blob (or file) cost split by each container's bytes
(--blob-sizes) or each share's used bytes (provisioned quota on premium file
accounts). Disks and snapshots are billed per resource, so their cost is exact.
Every row says which via `cost_basis`.
"""

from __future__ import annotations

import html
import json
from collections import defaultdict

from .common import (classify_scope, env_from_name, norm_id, parse_resource_id, resolve_environment,
                     tag_get, write_outputs)
from .inventory import SubscriptionInventory, cluster_for_rg
from .k8s import PvcInfo, backing_key_container, backing_key_disk, backing_key_share, lookup
from .storage import PVC_NS_TAGS, PVC_TAGS, pvc_findings

DAYS_PER_MONTH = 30.4

GROUP = {
    "PVC_DISK": "PVC", "PVC_FILE": "PVC", "PVC_BLOB": "PVC",
    "BLOB_CONTAINER": "Blob", "ACCOUNT_BLOB": "Blob",
    "FILE_SHARE": "Files", "ACCOUNT_FILES": "Files",
}

ITEM_FIELDS = [
    "group", "category", "environment", "env_source", "subscription", "resource_group",
    "storage_account", "container_or_share", "resource", "cluster", "namespace", "pvc",
    "workload", "storage_class", "sku", "size_gib", "used_gib", "cost", "monthly_run_rate",
    "cost_basis", "meters", "findings", "scope", "item_id",
]


def _bucket(subcat: str) -> str:
    s = (subcat or "").lower()
    if "snapshot" in s:
        return "snapshot"
    if "managed disk" in s or "ultra disk" in s or "disk" in s and "page" not in s:
        return "disk"
    if "file" in s:
        return "files"
    if "table" in s:
        return "tables"
    if "queue" in s:
        return "queues"
    if any(k in s for k in ("blob", "data lake", "general purpose", "storage v2", "archive",
                            "hot", "cool", "cold")):
        return "blob"
    return "other"


class _Costs:
    """Per-subscription cost rows indexed by lowercased ResourceId."""

    def __init__(self, rows: list[dict]):
        self.by_rid: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.meters: dict[str, set] = defaultdict(set)
        for r in rows:
            rid = norm_id(r["resource_id"])
            self.by_rid[rid][_bucket(r["meter_subcategory"])] += r["cost"]
            if r["meter_subcategory"]:
                self.meters[rid].add(r["meter_subcategory"])

    def take(self, rid_l: str) -> tuple[dict[str, float], set]:
        """Pop a resource's costs (and any sub-resource rows under it)."""
        out: dict[str, float] = defaultdict(float)
        meters: set = set()
        for k in [k for k in self.by_rid if k == rid_l or k.startswith(rid_l + "/")]:
            for b, v in self.by_rid.pop(k).items():
                out[b] += v
            meters |= self.meters.pop(k, set())
        return out, meters


def build_items(invs: list[SubscriptionInventory], pvc_index: dict[str, PvcInfo],
                costs_by_sub: dict[str, list[dict]], window_days: int,
                env_tag_keys: tuple[str, ...], scope_prefix: str) -> list[dict]:
    items: list[dict] = []
    run_rate = lambda c: round(c / max(window_days, 1) * DAYS_PER_MONTH, 2)

    for inv in invs:
        costs = _Costs(costs_by_sub.get(inv.sub_id, []))
        cluster_tags = {c["name"]: c.get("tags") or {} for c in inv.clusters}

        def env_for(tags=None, rg="", ns_labels=None, ns="", cluster="", extra_names=(),
                    parent_tags=None):
            rg_tags = inv.rg_tags.get((rg or "").lower(), {})
            cands = [
                ("namespace-label", tag_get(ns_labels, *env_tag_keys)),
                ("resource-tag", tag_get(tags, *env_tag_keys)),
                ("account-tag", tag_get(parent_tags, *env_tag_keys)),
                ("namespace-name", env_from_name(ns)),
                ("cluster-tag", tag_get(cluster_tags.get(cluster), *env_tag_keys)),
                ("rg-tag", tag_get(rg_tags, *env_tag_keys)),
            ]
            cands += [(f"{src}-name", env_from_name(n)) for src, n in extra_names]
            cands += [("rg-name", env_from_name(rg)), ("cluster-name", env_from_name(cluster)),
                      ("subscription-name", env_from_name(inv.sub_name))]
            return resolve_environment(cands)

        def add(**kw):
            cost = round(kw.pop("cost_raw", 0.0), 4)
            if cost == 0 and not kw.get("size_gib") and not kw.get("used_gib"):
                return
            kw.setdefault("subscription", inv.sub_id)
            row = {f: "" for f in ITEM_FIELDS}
            row.update(kw)
            row["group"] = GROUP.get(row["category"], "Other")
            row["cost"] = round(cost, 2)
            row["monthly_run_rate"] = run_rate(cost)
            items.append(row)

        def k8s_cols(info: PvcInfo | None, tags: dict, rg: str) -> dict:
            return {
                "cluster": (info.cluster if info else "") or cluster_for_rg(inv, rg),
                "namespace": (info.namespace if info else "") or tag_get(tags, *PVC_NS_TAGS),
                "pvc": (info.pvc if info else "") or tag_get(tags, *PVC_TAGS),
                "workload": ", ".join(info.workloads) if info else "",
                "storage_class": info.storage_class if info else "",
                "used_gib": round(info.used_bytes / 2**30, 2)
                if info and info.used_bytes is not None else "",
            }

        # ---- managed disks (exact cost) ----
        for d in inv.disks:
            rid_l = norm_id(d["id"])
            c, meters = costs.take(rid_l)
            p, tags = d.get("properties") or {}, d.get("tags") or {}
            rg = parse_resource_id(d["id"])["resource_group"]
            info = lookup(pvc_index, backing_key_disk(d["id"]))
            kc = k8s_cols(info, tags, rg)
            if kc["pvc"]:
                cat = "PVC_DISK"
            elif p.get("diskState") == "Unattached":
                cat = "UNATTACHED_DISK"
            elif kc["cluster"]:
                cat = "AKS_NODE_DISK"
            elif p.get("osType"):
                cat = "VM_OS_DISK"
            else:
                cat = "VM_DATA_DISK"
            env, src = env_for(tags, rg, info.namespace_labels if info else None, kc["namespace"],
                               kc["cluster"], [("disk", d["name"])])
            f = pvc_findings(info)
            if cat == "UNATTACHED_DISK" and not (info and info.workloads):
                f.append("UNATTACHED")
            add(category=cat, environment=env, env_source=src, resource_group=rg,
                resource=d["name"], sku=(d.get("sku") or {}).get("name", ""),
                size_gib=p.get("diskSizeGB", ""), cost_raw=sum(c.values()), cost_basis="exact",
                meters="; ".join(sorted(meters)), findings="; ".join(f),
                scope=classify_scope(tags, scope_prefix), item_id=d["id"], **kc)

        # ---- snapshots (exact cost) ----
        live = {norm_id(d["id"]) for d in inv.disks}
        for s in inv.snapshots:
            c, meters = costs.take(norm_id(s["id"]))
            p, tags = s.get("properties") or {}, s.get("tags") or {}
            rg = parse_resource_id(s["id"])["resource_group"]
            src_id = (p.get("creationData") or {}).get("sourceResourceId", "")
            env, src = env_for(tags, rg, extra_names=[("snapshot", s["name"])])
            f = []
            if src_id and "/disks/" in src_id.lower() and norm_id(src_id) not in live:
                f.append("ORPHANED")
            if not p.get("incremental"):
                f.append("FULL_SNAPSHOT")
            add(category="SNAPSHOT", environment=env, env_source=src, resource_group=rg,
                resource=s["name"], sku=(s.get("sku") or {}).get("name", ""),
                size_gib=p.get("diskSizeGB", ""), cost_raw=sum(c.values()), cost_basis="exact",
                meters="; ".join(sorted(meters)), findings="; ".join(f),
                cluster=cluster_for_rg(inv, rg),
                pvc=tag_get(tags, *PVC_TAGS), namespace=tag_get(tags, *PVC_NS_TAGS),
                scope=classify_scope(tags, scope_prefix), item_id=s["id"])

        # ---- storage accounts -> containers / shares / tables / queues ----
        for a in inv.accounts:
            c, meters = costs.take(a["id_l"])
            rg, acct = a["resource_group"], a["name"]
            scope = classify_scope(a["tags"], scope_prefix)
            base = dict(resource_group=rg, storage_account=acct, sku=a["sku"], scope=scope,
                        meters="; ".join(sorted(meters)))

            # blob: split the account's blob cost across containers
            blob_cost = c.pop("blob", 0.0)
            conts = a["containers"]
            sized = [x for x in conts if x["bytes"] is not None]
            weights = {x["name"]: x["bytes"] + (x["version_snapshot_deleted_bytes"] or 0) for x in sized}
            wsum = sum(weights.values())
            lifecycle_flag = "NO_LIFECYCLE_POLICY" if a["lifecycle_policy"] is False else ""
            if conts and (wsum > 0 or len(conts) == 1):
                for x in conts:
                    if len(conts) == 1:
                        share, basis = 1.0, "account (single container)"
                    else:
                        share = weights.get(x["name"], 0) / wsum if wsum else 0
                        basis = "allocated by bytes" + (" (partial listing)" if x["partial"] else "")
                    info = lookup(pvc_index, backing_key_container(acct, x["name"]))
                    env, src = env_for(None, rg, info.namespace_labels if info else None,
                                       info.namespace if info else "", info.cluster if info else "",
                                       [("container", x["name"]), ("account", acct)],
                                       parent_tags=a["tags"])
                    f = pvc_findings(info) + ([lifecycle_flag] if lifecycle_flag else [])
                    hidden = x["version_snapshot_deleted_bytes"] or 0
                    if x["bytes"] and hidden > 0.2 * x["bytes"]:
                        f.append(f"HIDDEN_BYTES(versions/snapshots/soft-deleted {hidden / 2**30:.1f} GiB)")
                    hot = sum(v for k, v in x["bytes_by_tier"].items() if k.lower().startswith("hot"))
                    if hot > 100 * 2**30 and not a["lifecycle_policy"]:
                        f.append(f"HOT_TIER_NO_LIFECYCLE({hot / 2**30:.0f} GiB hot)")
                    add(category="PVC_BLOB" if info else "BLOB_CONTAINER", environment=env,
                        env_source=src, container_or_share=x["name"], resource=f"{acct}/{x['name']}",
                        size_gib=round(x["bytes"] / 2**30, 2) if x["bytes"] is not None else "",
                        cost_raw=blob_cost * share, cost_basis=basis, findings="; ".join(f),
                        item_id=f"{a['id']}/blobServices/default/containers/{x['name']}",
                        **base, **(_k8s_from(info)))
            elif blob_cost or (conts and a["blob_capacity_bytes"]):
                env, src = env_for(None, rg, extra_names=[("account", acct)], parent_tags=a["tags"])
                add(category="ACCOUNT_BLOB", environment=env, env_source=src,
                    container_or_share=f"({len(conts)} containers; run --blob-sizes to split)",
                    resource=acct,
                    size_gib=round(a["blob_capacity_bytes"] / 2**30, 2) if a["blob_capacity_bytes"] else "",
                    cost_raw=blob_cost, cost_basis="account total (not split)",
                    findings=lifecycle_flag, item_id=a["id"] + "#blob", **base)

            # files: split by used bytes (standard) or provisioned quota (premium FileStorage)
            file_cost = c.pop("files", 0.0)
            shares = a["shares"]
            premium = a["kind"].lower() == "filestorage"
            fw = {s["name"]: ((s["quota_gib"] or 0) * 2**30 if premium else (s["usage_bytes"] or 0))
                  for s in shares}
            fsum = sum(fw.values())
            if shares and (fsum > 0 or len(shares) == 1):
                for s in shares:
                    share = 1.0 if len(shares) == 1 else fw[s["name"]] / fsum
                    info = lookup(pvc_index, backing_key_share(acct, s["name"]))
                    env, src = env_for(None, rg, info.namespace_labels if info else None,
                                       info.namespace if info else "", info.cluster if info else "",
                                       [("share", s["name"]), ("account", acct)], parent_tags=a["tags"])
                    used = s["usage_bytes"]
                    f = pvc_findings(info)
                    if premium and used is not None and s["quota_gib"] and \
                            used / (s["quota_gib"] * 2**30) < 0.2 and s["quota_gib"] >= 100:
                        f.append(f"PREMIUM_SHARE_OVERPROVISIONED(used {100 * used / (s['quota_gib'] * 2**30):.0f}%)")
                    k = _k8s_from(info)
                    if used is not None:
                        k["used_gib"] = round(used / 2**30, 2)
                    add(category="PVC_FILE" if info else "FILE_SHARE", environment=env, env_source=src,
                        container_or_share=s["name"], resource=f"{acct}/{s['name']}",
                        size_gib=s["quota_gib"] or "", cost_raw=file_cost * share,
                        cost_basis="exact share of account" if len(shares) == 1 else
                        ("allocated by provisioned quota" if premium else "allocated by used bytes"),
                        findings="; ".join(f),
                        item_id=f"{a['id']}/fileServices/default/shares/{s['name']}", **base, **k)
            elif file_cost:
                env, src = env_for(None, rg, extra_names=[("account", acct)], parent_tags=a["tags"])
                add(category="ACCOUNT_FILES", environment=env, env_source=src,
                    container_or_share=f"({len(shares)} shares)", resource=acct, cost_raw=file_cost,
                    cost_basis="account total (not split)", item_id=a["id"] + "#files", **base)

            for bucket, cat in (("tables", "TABLES"), ("queues", "QUEUES"), ("disk", "UNMANAGED_DISKS"),
                                ("snapshot", "ACCOUNT_SNAPSHOTS"), ("other", "ACCOUNT_OTHER")):
                if c.get(bucket):
                    env, src = env_for(None, rg, extra_names=[("account", acct)], parent_tags=a["tags"])
                    add(category=cat, environment=env, env_source=src, resource=acct,
                        cost_raw=c[bucket], cost_basis="exact (account meter)",
                        item_id=f"{a['id']}#{bucket}", **base)

        # ---- billed resources not in the live inventory (deleted mid-window, VMSS disks, ...) ----
        for rid_l in list(costs.by_rid):
            c, meters = costs.take(rid_l)
            total = sum(c.values())
            if not total:
                continue
            pr = parse_resource_id(rid_l)
            t = pr["type"]
            if not rid_l:
                cat = "UNATTRIBUTED"
            elif "virtualmachinescalesets" in t:
                cat = "AKS_NODE_DISK" if cluster_for_rg(inv, pr["resource_group"]) else "VMSS_DISK"
            elif t.endswith("/disks"):
                cat = "DELETED_DISK"
            elif t.endswith("/snapshots"):
                cat = "DELETED_SNAPSHOT"
            elif t.startswith("microsoft.storage/"):
                cat = "DELETED_STORAGE_ACCOUNT"
            elif t.startswith("microsoft.netapp/"):
                cat = "NETAPP"
            else:
                cat = "OTHER"
            env, src = env_for(None, pr["resource_group"], extra_names=[("resource", pr["name"])])
            add(category=cat, environment=env, env_source=src, resource_group=pr["resource_group"],
                resource=pr["name"] or "(no resource id)", cluster=cluster_for_rg(inv, pr["resource_group"]),
                cost_raw=total, cost_basis="exact", meters="; ".join(sorted(meters)),
                item_id=rid_l or "(unattributed)")

    items.sort(key=lambda r: r["cost"], reverse=True)
    return items


def _k8s_from(info: PvcInfo | None) -> dict:
    if not info:
        return {}
    return {"cluster": info.cluster, "namespace": info.namespace, "pvc": info.pvc,
            "workload": ", ".join(info.workloads), "storage_class": info.storage_class,
            "used_gib": round(info.used_bytes / 2**30, 2) if info.used_bytes is not None else ""}


# ---------------------------------------------------------------- rollups

def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def rollup(items: list[dict], keys: list[str], where=None) -> list[dict]:
    agg: dict[tuple, dict] = {}
    rows = [i for i in items if (where is None or where(i))]
    total = sum(i["cost"] for i in rows)
    for i in rows:
        k = tuple(i.get(x) or "(none)" for x in keys)
        a = agg.setdefault(k, {**dict(zip(keys, k)), "items": 0, "size_gib": 0.0,
                               "used_gib": 0.0, "cost": 0.0, "monthly_run_rate": 0.0})
        a["items"] += 1
        a["size_gib"] += _num(i["size_gib"])
        a["used_gib"] += _num(i["used_gib"])
        a["cost"] += i["cost"]
        a["monthly_run_rate"] += i["monthly_run_rate"]
    out = []
    for a in agg.values():
        for f in ("size_gib", "used_gib", "cost", "monthly_run_rate"):
            a[f] = round(a[f], 2)
        a["pct_of_total"] = round(100 * a["cost"] / total, 1) if total else 0.0
        out.append(a)
    return sorted(out, key=lambda r: r["cost"], reverse=True)


ROLLUPS = [
    ("storage_spend_by_group", ["group"], None),
    ("storage_spend_by_category", ["group", "category"], None),
    ("storage_spend_by_environment", ["environment"], None),
    ("storage_spend_by_env_group", ["environment", "group", "category"], None),
    ("storage_spend_by_storage_account", ["environment", "subscription", "storage_account"],
     lambda i: bool(i["storage_account"])),
    ("storage_spend_by_namespace", ["cluster", "namespace", "environment"],
     lambda i: bool(i["namespace"])),
    ("storage_spend_by_workload", ["cluster", "namespace", "workload", "environment"],
     lambda i: bool(i["namespace"])),
]
ROLLUP_TAIL = ["items", "size_gib", "used_gib", "cost", "monthly_run_rate", "pct_of_total"]


def write_report(items: list[dict], output_dir: str, currency: str, window_days: int,
                 meta: dict, verbose: bool = True) -> dict:
    write_outputs(output_dir, "storage_spend_items", items, ITEM_FIELDS)
    rolls = {}
    for name, keys, where in ROLLUPS:
        rows = rollup(items, keys, where)
        write_outputs(output_dir, name, rows, keys + ROLLUP_TAIL)
        rolls[name] = (keys, rows)

    total = round(sum(i["cost"] for i in items), 2)
    by_group = {r["group"]: r["cost"] for r in rolls["storage_spend_by_group"][1]}
    summary = {
        "currency": currency, "window_days": window_days, "total": total,
        "monthly_run_rate": round(total / max(window_days, 1) * DAYS_PER_MONTH, 2),
        "by_group": by_group, "items": len(items),
        "environments": {r["environment"]: r["cost"] for r in rolls["storage_spend_by_environment"][1]},
        "allocated_share_pct": round(100 * sum(i["cost"] for i in items if "allocated" in i["cost_basis"])
                                     / total, 1) if total else 0.0,
        "unsplit_account_cost": round(sum(i["cost"] for i in items
                                          if i["category"] in ("ACCOUNT_BLOB", "ACCOUNT_FILES")), 2),
    }
    _write_html(f"{output_dir}/storage_report.html", items, rolls, summary, meta)
    if verbose:
        groups = " | ".join(f"{k}={v:,.2f}" for k, v in by_group.items())
        print(f"[spend] {window_days}d storage total={total:,.2f} {currency} "
              f"(~{summary['monthly_run_rate']:,.2f}/mo) | {groups} | items={len(items)}")
        print(f"[spend] report: {output_dir}/storage_report.html")
    return summary


# ---------------------------------------------------------------- HTML

_CSS = """
:root{--bg:#fff;--fg:#1d1d1f;--muted:#6b6b70;--line:#e5e5ea;--card:#f7f7f9;--accent:#2f5bd3;--bar:#c9d6f5}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--fg:#ececef;--muted:#9a9aa2;--line:#2c2c31;--card:#1c1c20;--accent:#7ea0ff;--bar:#2c3b66}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1200px;margin:0 auto;padding:24px 16px 64px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:32px 0 8px}
.muted{color:var(--muted)}.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:20px 0}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}.tile b{display:block;font-size:20px;margin-top:4px;font-variant-numeric:tabular-nums}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}th{background:var(--card);font-weight:600;position:sticky;top:0}
td.n{text-align:right;font-variant-numeric:tabular-nums}tr:last-child td{border-bottom:0}
.bar{position:relative}.bar span{position:absolute;left:0;top:3px;bottom:3px;background:var(--bar);border-radius:3px;z-index:0}.bar em{position:relative;font-style:normal;z-index:1}
.f{color:#c2410c}@media (prefers-color-scheme:dark){.f{color:#fb923c}}code{font-size:12px}
"""


def _table(keys: list[str], rows: list[dict], money: set, limit: int | None = None) -> str:
    rows = rows[:limit] if limit else rows
    maxc = max((r.get("cost", 0) for r in rows), default=0) or 1
    h = ["<div class=wrap><table><tr>" + "".join(f"<th>{html.escape(k)}</th>" for k in keys) + "</tr>"]
    for r in rows:
        tds = []
        for k in keys:
            v = r.get(k, "")
            if k == "cost":
                w = 100 * (v or 0) / maxc
                tds.append(f"<td class='n bar'><span style='width:{w:.0f}%'></span><em>{v:,.2f}</em></td>")
            elif k in money or isinstance(v, (int, float)) and not isinstance(v, bool):
                tds.append(f"<td class=n>{v:,.2f}</td>" if isinstance(v, float) else f"<td class=n>{v}</td>")
            elif k == "findings" and v:
                tds.append(f"<td class=f>{html.escape(str(v))}</td>")
            else:
                tds.append(f"<td>{html.escape(str(v))}</td>")
        h.append("<tr>" + "".join(tds) + "</tr>")
    return "\n".join(h) + "</table></div>"


def _write_html(path: str, items, rolls, summary, meta) -> None:
    cur = summary["currency"]
    tiles = [("Storage spend", f"{summary['total']:,.2f} {cur}"),
             ("Monthly run-rate", f"{summary['monthly_run_rate']:,.2f} {cur}")]
    tiles += [(g, f"{v:,.2f}") for g, v in summary["by_group"].items()]
    money = {"cost", "monthly_run_rate"}
    sections = [
        ("By group (PVC / Blob / Files / Other)", "storage_spend_by_group"),
        ("By environment", "storage_spend_by_environment"),
        ("By environment and category", "storage_spend_by_env_group"),
        ("By category", "storage_spend_by_category"),
        ("By storage account", "storage_spend_by_storage_account"),
        ("By Kubernetes namespace", "storage_spend_by_namespace"),
        ("By Kubernetes workload (Deployment / StatefulSet)", "storage_spend_by_workload"),
    ]
    body = [f"<h1>Azure storage spend</h1><p class=muted>{summary['window_days']}-day window · "
            f"{html.escape(', '.join(meta.get('subscriptions', [])))} · generated {meta.get('generated', '')}"
            f"{' · clusters: ' + html.escape(', '.join(meta['clusters'])) if meta.get('clusters') else ''}</p>"]
    body.append("<div class=tiles>" + "".join(
        f"<div class=tile><span class=muted>{html.escape(t)}</span><b>{v}</b></div>" for t, v in tiles) + "</div>")
    notes = []
    if summary["unsplit_account_cost"]:
        notes.append(f"{summary['unsplit_account_cost']:,.2f} {cur} is storage-account cost not split "
                     f"by container (rerun with <code>--blob-sizes</code>, needs Storage Blob Data Reader).")
    if summary["allocated_share_pct"]:
        notes.append(f"{summary['allocated_share_pct']}% of spend is allocated (container/share share of an "
                     f"account bill, by bytes); disks and snapshots are exact.")
    if not meta.get("clusters"):
        notes.append("No kube context was scanned: PVC rows come from Azure Disk CSI tags only, "
                     "so workload and usage columns are empty (pass <code>--kube-context</code>).")
    if notes:
        body.append("<p class=muted>" + "<br>".join(notes) + "</p>")
    for title, key in sections:
        keys, rows = rolls[key]
        if rows:
            body.append(f"<h2>{html.escape(title)}</h2>" + _table(keys + ROLLUP_TAIL, rows, money))
    item_keys = ["group", "category", "environment", "storage_account", "container_or_share", "resource",
                 "cluster", "namespace", "pvc", "workload", "sku", "size_gib", "used_gib", "cost",
                 "monthly_run_rate", "cost_basis", "findings"]
    body.append(f"<h2>Top items</h2><p class=muted>Top 200 of {len(items)}; full list in "
                f"<code>storage_spend_items.csv</code>.</p>" + _table(item_keys, items, money, 200))
    doc = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
           f"<meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>Azure Storage Spend</title><style>{_CSS}</style></head>"
           f"<body><main>{''.join(body)}</main>"
           f"<script type='application/json' id=summary>{html.escape(json.dumps(summary, default=str))}</script>"
           f"</body></html>")
    with open(path, "w") as fh:
        fh.write(doc)
