"""azure-waste-radar CLI."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

from . import __version__
from .common import DEFAULT_ENV_TAG_KEYS, write_json

STORAGE_FLAGS = {
    "snapshots": "snapshot age pile-up, orphans, full (non-incremental) snapshots",
    "premium-v2": "Premium SSD v1 / Ultra disks that fit Premium SSD v2 or Standard SSD (Azure Monitor IOPS/MBps)",
    "pvc": "AKS PVC-backed volumes (Azure Disk CSI tags + in-cluster PVC/workload/usage join)",
    "unattached": "managed disks in state Unattached",
    "blob-lifecycle": "storage accounts with blob data and no lifecycle-management policy",
}
COMPUTE_FLAGS = {
    "spot": "AKS user node pools / fleet-managed VMSS on Regular (on-demand) priority",
    "arm": "x86 sizes with an Arm64 (Cobalt/Ampere) equivalent",
    "low-cpu": "VMs/VMSS with avg CPU under 10 pct and peak under 40 pct",
    "prev-gen": "previous-generation sizes with current successors",
    "schedule": "daily busy/idle pattern (start/stop candidates) from free hourly CPU",
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="azure-waste-radar",
        description="Scan Azure subscriptions for storage and compute cost-waste findings and an "
                    "itemized storage spend report (PVCs / blob containers / file shares / other, by "
                    "environment, namespace and workload). Read-only. Every result set is written as "
                    "both CSV and JSON.")
    g_s = p.add_argument_group("storage checks")
    g_s.add_argument("--storage", action="store_true", help="run ALL storage checks")
    for flag, desc in STORAGE_FLAGS.items():
        g_s.add_argument(f"--{flag}", action="store_true", help=desc)

    g_c = p.add_argument_group("compute checks")
    g_c.add_argument("--compute", action="store_true", help="run ALL compute checks")
    for flag, desc in COMPUTE_FLAGS.items():
        g_c.add_argument(f"--{flag}", action="store_true", help=desc)

    g_b = p.add_argument_group("spend / billing")
    g_b.add_argument("--storage-spend", action="store_true",
                     help="itemized storage spend report (Cost Management x inventory x Kubernetes)")
    g_b.add_argument("--billing", action="store_true", help="daily subscription cost, by service")
    g_b.add_argument("--billing-days", type=int, default=30, help="cost window in days (default 30)")
    g_b.add_argument("--blob-sizes", action="store_true",
                     help="list blobs to size each container so account cost can be split per container "
                          "(data plane; needs Storage Blob Data Reader)")
    g_b.add_argument("--max-blobs-per-container", type=int, default=200_000,
                     help="cap for --blob-sizes listing per container (default 200000; partial rows are marked)")
    g_b.add_argument("--meter-category", action="append",
                     help="Cost Management MeterCategory to treat as storage (repeatable; "
                          "default: Storage, Azure NetApp Files)")

    g_k = p.add_argument_group("kubernetes join")
    g_k.add_argument("--kube-context", action="append", default=[],
                     help="kubectl context of an AKS cluster to join PVCs/workloads from (repeatable)")
    g_k.add_argument("--kube-all-contexts", action="store_true", help="use every context in kubeconfig")
    g_k.add_argument("--no-kube-usage", action="store_true",
                     help="skip kubelet stats/summary (PVC used bytes; needs 'get nodes/proxy')")

    p.add_argument("--all", action="store_true", help="run every check and the spend report")
    p.add_argument("--subscription", action="append",
                   help="subscription id or name (repeatable; default: every enabled subscription)")
    p.add_argument("--output-dir", default="waste-radar-output", help="output directory (CSV + JSON)")
    p.add_argument("--snapshot-age-days", type=int, default=7, help="flag snapshots older than this (default 7)")
    p.add_argument("--lookback-days", type=int, default=14, help="Azure Monitor lookback window (default 14)")
    p.add_argument("--schedule-tz-offset", type=int, default=0,
                   help="hours from UTC for --schedule active-window labels (default 0)")
    p.add_argument("--scope-tag-prefix", default="TESSELL_",
                   help="tag-key prefix used to classify remediation scope (default TESSELL_)")
    p.add_argument("--env-tag-keys", default=",".join(DEFAULT_ENV_TAG_KEYS),
                   help="comma-separated tag / namespace-label keys holding the environment "
                        f"(default {','.join(DEFAULT_ENV_TAG_KEYS)}); names are the fallback")
    p.add_argument("--json", action="store_true", help="print summary as JSON to stdout")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args(argv)

    opt = lambda f: getattr(args, f.replace("-", "_"))
    storage_checks = {f for f in STORAGE_FLAGS if opt(f) or args.storage or args.all}
    compute_checks = {f for f in COMPUTE_FLAGS if opt(f) or args.compute or args.all}
    run_spend = args.storage_spend or args.all
    run_billing = args.billing or args.all
    if not (storage_checks or compute_checks or run_spend or run_billing):
        p.error("nothing to scan: pass --all, --storage-spend, --storage/--compute/--billing, or "
                "individual check flags")
    verbose = not args.json
    env_keys = tuple(k.strip() for k in args.env_tag_keys.split(",") if k.strip())

    from .common import AzureClient, AzureError, resolve_subscriptions
    try:
        from azure.identity import CredentialUnavailableError  # noqa: F401
        client = AzureClient()
        subs = resolve_subscriptions(client, args.subscription)
    except ImportError:
        p.error("missing dependency: pip install azure-identity requests")
    except AzureError as exc:
        p.error(f"Azure API error while listing subscriptions: {exc}")
    except Exception as exc:  # ClientAuthenticationError / CredentialUnavailableError
        p.error("no usable Azure credentials. Run `az login` (or set AZURE_CLIENT_ID / AZURE_TENANT_ID / "
                f"AZURE_CLIENT_SECRET, or run with a managed identity). Detail: {str(exc).splitlines()[0]}")
    if not subs:
        p.error("no enabled subscriptions visible to this identity (or none matched --subscription)")

    summary: dict = {"subscriptions": [f"{s['id']} ({s['name']})" for s in subs],
                     "output_dir": args.output_dir,
                     "checks": {"storage": sorted(storage_checks), "compute": sorted(compute_checks),
                                "storage_spend": run_spend, "billing": run_billing}}

    # ---- kubernetes join ----
    pvc_index: dict = {}
    contexts = list(args.kube_context)
    if args.kube_all_contexts:
        from .k8s import list_contexts
        contexts = list_contexts()
    if contexts and ("pvc" in storage_checks or run_spend):
        from .k8s import collect as kcollect, index_by_backing
        infos, kerrs = kcollect(contexts, usage=not args.no_kube_usage, verbose=verbose)
        pvc_index = index_by_backing(infos)
        summary["kubernetes"] = {"contexts": contexts, "pvcs": len(infos), "errors": kerrs}

    # ---- inventory (once, shared) ----
    from .inventory import collect
    need_inv = storage_checks or compute_checks or run_spend
    invs = []
    if need_inv:
        want_accounts = run_spend or "blob-lifecycle" in storage_checks
        invs = [collect(client, s, want_accounts=want_accounts, blob_sizes=args.blob_sizes and run_spend,
                        max_blobs_per_container=args.max_blobs_per_container, verbose=verbose) for s in subs]

    if storage_checks:
        from .storage import scan_storage
        summary["storage"] = scan_storage(client, invs, pvc_index, args.output_dir, args.snapshot_age_days,
                                          args.lookback_days, args.scope_tag_prefix, storage_checks, verbose)
    if compute_checks:
        from .compute import scan_compute
        summary["compute"] = scan_compute(client, invs, args.output_dir, args.lookback_days,
                                          args.scope_tag_prefix, compute_checks, verbose,
                                          args.schedule_tz_offset)
    if run_spend:
        from .costs import DEFAULT_METER_CATEGORIES, storage_costs
        from .report import build_items, write_report
        costs_by_sub, currency, cost_errors = {}, "USD", []
        for s in subs:
            try:
                costs_by_sub[s["id"]], currency = storage_costs(
                    client, s["id"], args.billing_days, args.meter_category or DEFAULT_METER_CATEGORIES)
            except AzureError as exc:
                cost_errors.append(f"{s['id']}: {exc}")
                if verbose:
                    print(f"[spend] cost data unavailable for {s['id']} ({exc.status}); sizes only. "
                          f"Needs 'Cost Management Reader'.")
        items = build_items(invs, pvc_index, costs_by_sub, args.billing_days, env_keys, args.scope_tag_prefix)
        summary["storage_spend"] = write_report(
            items, args.output_dir, currency, args.billing_days,
            {"subscriptions": [s["name"] or s["id"] for s in subs],
             "clusters": sorted({i.cluster for i in pvc_index.values()}),
             "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}, verbose)
        if cost_errors:
            summary["storage_spend"]["cost_errors"] = cost_errors
    if run_billing:
        from .costs import scan_billing
        summary["billing"] = scan_billing(client, subs, args.output_dir, args.billing_days, verbose)

    errs = [e for inv in invs for e in inv.errors]
    if errs:
        summary["inventory_errors"] = errs[:200]
        if verbose:
            print(f"[warn] {len(errs)} partial-read errors (permissions/throttling); see summary.json")

    from .common import write_combined
    summary["combined_findings"] = write_combined(args.output_dir)
    write_json(f"{args.output_dir}/summary.json", [summary])
    if args.json:
        print(json.dumps(summary, indent=2, default=str))
    else:
        print(f"CSV + JSON results written to: {args.output_dir}/ (consolidated: findings.csv / findings.json)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
