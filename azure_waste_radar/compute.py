"""VM / VMSS / AKS node-pool findings (Azure equivalents of aws-waste-radar's EC2 checks).

  --spot      AKS User node pools and autoscaled VMSS on Regular (on-demand) priority
  --arm       x86 sizes with an Arm64 (Cobalt / Ampere) equivalent  (Graviton analogue)
  --low-cpu   Azure Monitor 'Percentage CPU' avg < 10% and peak < 40% over the lookback
  --prev-gen  v1-v3 / A / Basic sizes with a current-generation successor
  --schedule  daily busy/idle pattern from free hourly 'Percentage CPU' (start/stop candidates)
"""

from __future__ import annotations

import re

from .common import (API, AzureError, classify_scope, hourly_profile, metric_series, parse_resource_id,
                     write_outputs)

COMPUTE_CHECKS = {"spot", "arm", "low-cpu", "prev-gen", "schedule"}
LOW_CPU_AVG, LOW_CPU_PEAK = 10.0, 40.0
SCHED_MIN_IDLE_HOURS, SCHED_ABS_FLOOR, SCHED_PEAK_FRAC, SCHED_MIN_POINTS = 6, 3.0, 0.30, 24

_SIZE_RE = re.compile(r"^(?:Standard|Basic)_([A-Z]+)(\d+)([a-z]*)(?:-\d+)?(?:_v(\d+))?", re.I)


def parse_size(size: str) -> dict:
    m = _SIZE_RE.match(size or "")
    if not m:
        return {"family": "", "cores": "", "features": "", "version": 1}
    return {"family": m.group(1).upper(), "cores": m.group(2), "features": m.group(3).lower(),
            "version": int(m.group(4) or 1)}


def arm_equivalent(size: str) -> str:
    """D4s_v5 -> D4ps_v6, E8ds_v5 -> E8pds_v6, B2ms -> B2ps_v2 ... '' if none / already Arm."""
    p = parse_size(size)
    f, feats = p["family"], p["features"]
    if "p" in feats or not f:
        return ""
    if f in ("D", "E") and "s" in feats:
        new = "p" + ("l" if "l" in feats else "") + ("d" if "d" in feats else "") + "s"
        return f"Standard_{f}{p['cores']}{new}_v6"
    if f == "B" and "s" in feats:
        return f"Standard_B{p['cores']}ps_v2"
    return ""


def prev_gen_successor(size: str) -> str:
    p = parse_size(size)
    f, v = p["family"], p["version"]
    if size.startswith("Basic_") or f == "A":
        return "B-series v2 / Dasv5"
    if f in ("D", "E", "F") and v <= 3 and not (f == "F" and v == 2):
        return f"{f}-series v5/v6"
    if f in ("DS", "GS", "G"):
        return "Dsv5 / Esv5"
    if f == "NV" and v < 3:
        return "NVadsA10_v5"
    return ""


def _schedule(profile, n_points, tz):
    if n_points < SCHED_MIN_POINTS:
        return {"finding": "NEEDS_MONITORING", "note": f"only {n_points} hourly points"}
    have = [v for v in profile if v is not None]
    pk = max(have) if have else 0.0
    thr = max(SCHED_ABS_FLOOR, SCHED_PEAK_FRAC * pk)
    active = [h for h, v in enumerate(profile) if v is not None and v >= thr]
    idle = 24 - len(active)
    if not active or idle < SCHED_MIN_IDLE_HOURS:
        return {"finding": ""}
    return {"finding": "SCHEDULE_CANDIDATE",
            "active_window": f"{min(active):02d}:00-{max(active) + 1:02d}:00",
            "busy_hours": len(active), "idle_hours": idle, "peak_hour_cpu_pct": round(pk, 1),
            "est_compute_savings_pct": round(100 * idle / 24), "note": f"local hours (UTC{tz:+d})"}


def scan_compute(client, invs, output_dir: str, lookback_days: int, scope_prefix: str,
                 checks: set | None = None, verbose: bool = True, schedule_tz_offset: int = 0) -> dict:
    checks = checks or COMPUTE_CHECKS
    rows, sched_rows = [], []

    for inv in invs:
        base = f"/subscriptions/{inv.sub_id}/providers/Microsoft.Compute"
        targets = []
        try:
            vms = {v["id"].lower(): v for v in client.list(f"{base}/virtualMachines", API["compute"])}
            for st in client.list(f"{base}/virtualMachines", API["compute"], statusOnly="true"):
                statuses = ((st.get("properties") or {}).get("instanceView") or {}).get("statuses") or []
                power = next((s["code"].split("/")[-1] for s in statuses
                              if s.get("code", "").startswith("PowerState/")), "")
                if st["id"].lower() in vms:
                    vms[st["id"].lower()]["_power"] = power
            for v in vms.values():
                if v.get("_power", "running") != "running":
                    continue
                pr = v.get("properties") or {}
                targets.append({"kind": "VM", "res": v, "size": (pr.get("hardwareProfile") or {}).get("vmSize", ""),
                                "priority": pr.get("priority", "Regular"), "count": 1,
                                "fleet": False, "pool": ""})
        except AzureError as exc:
            inv.errors.append(f"virtualMachines: {exc}")

        # AKS pools: mode + priority from the cluster model; VMSS gives the metrics resource
        pools = {}
        for c in inv.clusters:
            for ap in (c.get("properties") or {}).get("agentPoolProfiles") or []:
                pools[(((c.get("properties") or {}).get("nodeResourceGroup") or "").lower(), ap["name"])] = (c["name"], ap)
        try:
            for s in client.list(f"{base}/virtualMachineScaleSets", API["compute"]):
                tags = s.get("tags") or {}
                rg = parse_resource_id(s["id"])["resource_group"].lower()
                pool_name = tags.get("aks-managed-poolName", "")
                cluster, ap = pools.get((rg, pool_name), ("", {}))
                pr = s.get("properties") or {}
                prio = ap.get("scaleSetPriority") or (pr.get("virtualMachineProfile") or {}).get("priority", "Regular")
                count = (s.get("sku") or {}).get("capacity", 0)
                if not count:
                    continue
                targets.append({"kind": "AKS_POOL" if cluster else "VMSS", "res": s,
                                "size": (s.get("sku") or {}).get("name", ""), "priority": prio or "Regular",
                                "count": count, "pool": f"{cluster}/{pool_name}" if cluster else "",
                                "fleet": bool(cluster and ap.get("mode") == "User") or
                                any(k.lower().startswith("karpenter") for k in tags),
                                "system_pool": ap.get("mode") == "System"})
        except AzureError as exc:
            inv.errors.append(f"virtualMachineScaleSets: {exc}")

        for t in targets:
            res, size = t["res"], t["size"]
            tags = res.get("tags") or {}
            findings, cpu_avg, cpu_peak = [], None, None
            need_cpu = {"low-cpu", "schedule"} & checks
            series = {}
            if need_cpu:
                try:
                    series = metric_series(client, res["id"], ["Percentage CPU"], days=lookback_days,
                                           aggregation="Average")
                except AzureError as exc:
                    inv.errors.append(f"cpu {res['name']}: {exc}")
            pts = series.get("Percentage CPU") or []
            if pts:
                cpu_avg = sum(v for _, v in pts) / len(pts)
                cpu_peak = max(v for _, v in pts)
            if "spot" in checks and t["priority"] != "Spot" and t["fleet"]:
                findings.append("SPOT_CANDIDATE(user pool / fleet-managed, Regular priority)")
            if "arm" in checks and arm_equivalent(size):
                findings.append(f"ARM_CANDIDATE({size}->{arm_equivalent(size)})")
            if "prev-gen" in checks and prev_gen_successor(size):
                findings.append(f"PREV_GEN({size}->{prev_gen_successor(size)})")
            if "low-cpu" in checks and cpu_avg is not None and cpu_avg < LOW_CPU_AVG and cpu_peak < LOW_CPU_PEAK:
                findings.append(f"LOW_CPU(avg={cpu_avg:.1f}%,peak={cpu_peak:.1f}%)")
            if "schedule" in checks and t["kind"] != "AKS_POOL":
                sig = _schedule(hourly_profile(pts, schedule_tz_offset), len(pts), schedule_tz_offset)
                if sig["finding"]:
                    findings.append(sig["finding"])
                    sched_rows.append({"resource_id": res["id"], "name": res["name"], "size": size,
                                       **{k: sig.get(k, "") for k in ("finding", "active_window", "busy_hours",
                                                                       "idle_hours", "peak_hour_cpu_pct",
                                                                       "est_compute_savings_pct", "note")},
                                       "scope": classify_scope(tags, scope_prefix)})
            rows.append({
                "resource_id": res["id"], "name": res["name"], "kind": t["kind"], "subscription": inv.sub_id,
                "resource_group": parse_resource_id(res["id"])["resource_group"], "size": size,
                "count": t["count"], "priority": t["priority"], "aks_pool": t["pool"],
                "cpu_avg_pct": "" if cpu_avg is None else round(cpu_avg, 1),
                "cpu_peak_pct": "" if cpu_peak is None else round(cpu_peak, 1),
                "findings": "; ".join(findings), "scope": classify_scope(tags, scope_prefix),
            })

    fields = ["resource_id", "name", "kind", "subscription", "resource_group", "size", "count",
              "priority", "aks_pool", "cpu_avg_pct", "cpu_peak_pct", "findings", "scope"]
    write_outputs(output_dir, "vm_inventory", rows, fields)
    flagged = [r for r in rows if r["findings"]]
    write_outputs(output_dir, "vm_findings", flagged, fields)
    for check, token in {"spot": "SPOT_CANDIDATE", "arm": "ARM_CANDIDATE", "low-cpu": "LOW_CPU",
                         "prev-gen": "PREV_GEN"}.items():
        if check in checks:
            write_outputs(output_dir, f"vm_{check.replace('-', '_')}_candidates",
                          [r for r in flagged if token in r["findings"]], fields)
    if "schedule" in checks:
        write_outputs(output_dir, "vm_schedule_candidates", sched_rows,
                      ["resource_id", "name", "size", "finding", "active_window", "busy_hours", "idle_hours",
                       "peak_hour_cpu_pct", "est_compute_savings_pct", "scope", "note"])
    summary = {
        "targets": len(rows), "flagged": len(flagged),
        "spot_candidates": sum("SPOT_CANDIDATE" in r["findings"] for r in flagged),
        "arm_candidates": sum("ARM_CANDIDATE" in r["findings"] for r in flagged),
        "low_cpu": sum("LOW_CPU" in r["findings"] for r in flagged),
        "prev_gen": sum("PREV_GEN" in r["findings"] for r in flagged),
        "schedule_candidates": len(sched_rows),
    }
    if verbose:
        print(f"[compute] checks={sorted(checks)} " + " | ".join(f"{k}: {v}" for k, v in summary.items()))
    return summary
