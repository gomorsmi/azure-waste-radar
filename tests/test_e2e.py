import csv
import json

import pytest

import azure_waste_radar.common as common
import azure_waste_radar.k8s as k8s
from azure_waste_radar.cli import main
from azure_waste_radar.common import env_from_name, parse_resource_id
from azure_waste_radar.compute import arm_equivalent, parse_size, prev_gen_successor

from fake_azure import FakeAzure, fake_kubectl


@pytest.fixture
def fake(monkeypatch):
    holder = {"client": None, "cost_status": None}

    def factory(*a, **kw):
        holder["client"] = FakeAzure(cost_status=holder["cost_status"])
        return holder["client"]

    monkeypatch.setattr(common, "AzureClient", factory)
    monkeypatch.setattr(k8s, "_kubectl", fake_kubectl)
    monkeypatch.setattr(k8s.shutil, "which", lambda _: "/usr/bin/kubectl")
    return holder


def _items(out):
    with open(out / "storage_spend_items.csv") as f:
        return list(csv.DictReader(f))


def _by(items, **kw):
    return [i for i in items if all(i[k] == v for k, v in kw.items())]


def test_full_run_itemizes_and_joins(fake, tmp_path):
    out = tmp_path / "o"
    assert main(["--all", "--blob-sizes", "--kube-context", "aks-prod", "--output-dir", str(out), "--json"]) == 0
    items = _items(out)

    # every cost dollar lands in exactly one item
    total = sum(float(i["cost"]) for i in items)
    assert total == pytest.approx(73.22 + 76.80 + 19.71 + 38.01 + 12.80 + 420 + 8.10 + 6 + 2.5 + 55 + 9.99, abs=0.05)

    pg = _by(items, category="PVC_DISK", pvc="data-postgres-0")[0]
    assert pg["namespace"] == "payments" and pg["workload"] == "StatefulSet/postgres"
    assert pg["cluster"] == "aks-prod" and pg["environment"] == "prod" and pg["env_source"] == "namespace-label"
    assert pg["used_gib"] == "60.0" and "PVC_OVERPROVISIONED" in pg["findings"]
    assert pg["cost_basis"] == "exact"

    etl = _by(items, pvc="scratch-etl")[0]
    assert etl["category"] == "PVC_DISK" and "PV_RELEASED" in etl["findings"]

    files = _by(items, category="PVC_FILE")[0]
    assert files["workload"] == "Deployment/frontend" and float(files["cost"]) == 6.0
    assert files["used_gib"] == "40.0"

    # blob: 420 split by bytes (incl. hidden soft-deleted bytes) across 3 containers
    logs = {i["container_or_share"]: i for i in _by(items, storage_account="stprodlogs")}
    assert logs["pvc-5e6f"]["category"] == "PVC_BLOB" and logs["pvc-5e6f"]["namespace"] == "ml"
    assert logs["pvc-5e6f"]["environment"] == "staging"
    assert float(logs["app-logs"]["cost"]) == pytest.approx(420 * 600 / 1050, abs=0.01)
    assert float(logs["db-backups"]["cost"]) == pytest.approx(420 * 400 / 1050, abs=0.01)
    assert "HIDDEN_BYTES" in logs["db-backups"]["findings"]
    assert "HOT_TIER_NO_LIFECYCLE" in logs["app-logs"]["findings"]
    assert logs["app-logs"]["environment"] == "prod"            # rg-prod-core tag / name
    assert _by(items, category="TABLES")[0]["cost"] == "8.1"

    dev = _by(items, storage_account="stdevdata")[0]
    assert dev["environment"] == "dev" and dev["env_source"] == "account-tag"

    node = _by(items, category="AKS_NODE_DISK")[0]
    assert node["cluster"] == "aks-prod" and float(node["cost"]) == 55.0
    assert _by(items, category="DELETED_DISK")[0]["cost"] == "9.99"
    assert "ORPHANED" in _by(items, category="SNAPSHOT")[0]["findings"]
    assert "UNATTACHED" in _by(items, resource="old-data-01")[0]["findings"]

    # rollups exist and sum to total
    with open(out / "storage_spend_by_group.json") as f:
        groups = {r["group"]: r["cost"] for r in json.load(f)}
    assert set(groups) == {"PVC", "Blob", "Other"}   # the only file share is a PVC
    assert sum(groups.values()) == pytest.approx(total, abs=0.05)
    with open(out / "storage_spend_by_workload.json") as f:
        wl = {r["workload"] for r in json.load(f)}
    assert {"StatefulSet/postgres", "Deployment/frontend"} <= wl
    assert (out / "storage_report.html").read_text().count("<table") >= 5

    # storage checks
    with open(out / "storage_premium_v2.json") as f:
        prem = {r["name"]: r for r in json.load(f)}
    assert prem["pvc-0a1"]["recommended_sku"] == "PremiumV2_LRS"
    assert prem["jumpbox_OsDisk_1"]["recommended_sku"] == "StandardSSD_LRS"
    with open(out / "storage_blob_lifecycle.json") as f:
        assert {r["name"] for r in json.load(f)} == {"stprodlogs"}
    with open(out / "storage_k8s_pvc_volumes.json") as f:
        pvcs = {r["pvc"]: r for r in json.load(f)}
    assert {"data-postgres-0", "scratch-etl", "uploads", "datasets"} <= set(pvcs)

    # compute + billing + consolidated findings
    with open(out / "vm_findings.json") as f:
        vm = json.load(f)[0]
    assert "SPOT_CANDIDATE" in vm["findings"] and "ARM_CANDIDATE" in vm["findings"]
    with open(out / "billing_by_service.json") as f:
        assert json.load(f)[0]["service"] == "Virtual Machines"
    with open(out / "findings.json") as f:
        assert {r["source"] for r in json.load(f)} >= {"storage_spend_items", "storage_snapshots", "vm_findings"}


def test_without_blob_sizes_or_kube_account_cost_is_not_split(fake, tmp_path):
    out = tmp_path / "o"
    main(["--storage-spend", "--output-dir", str(out), "--json"])
    items = _items(out)
    acct = _by(items, category="ACCOUNT_BLOB", storage_account="stprodlogs")[0]
    assert float(acct["cost"]) == 420.0 and acct["cost_basis"] == "account total (not split)"
    # PVC disks still identified from CSI tags alone; workload unknown
    pg = _by(items, pvc="data-postgres-0")[0]
    assert pg["category"] == "PVC_DISK" and pg["workload"] == "" and pg["namespace"] == "payments"
    assert pg["cluster"] == "aks-prod"
    # single-container account gets the whole blob bill
    assert _by(items, storage_account="stdevdata")[0]["cost_basis"] == "account (single container)"


def test_no_cost_permission_still_reports_sizes(fake, tmp_path):
    fake["cost_status"] = 403
    out = tmp_path / "o"
    main(["--storage-spend", "--output-dir", str(out), "--json"])
    items = _items(out)
    assert items and all(float(i["cost"]) == 0 for i in items)
    assert _by(items, pvc="data-postgres-0")[0]["size_gib"] == "512"
    summary = json.loads((out / "summary.json").read_text())[0]
    assert summary["storage_spend"]["cost_errors"]


@pytest.mark.parametrize("name,env", [
    ("rg-prod-eus", "prod"), ("payments-stg", "staging"), ("rg-pre-prod", "staging"),
    ("stdevdata", "dev"), ("prodlogs01", "prod"), ("latest-builds", ""), ("rg-qa-1", "qa"),
    ("contoso-sandbox", "sandbox"), ("", ""),
])
def test_env_from_name(name, env):
    assert env_from_name(name) == env


def test_sizes():
    assert parse_size("Standard_E8-4ds_v5")["family"] == "E"
    assert arm_equivalent("Standard_D4s_v5") == "Standard_D4ps_v6"
    assert arm_equivalent("Standard_E16ds_v5") == "Standard_E16pds_v6"
    assert arm_equivalent("Standard_D4ps_v5") == ""
    assert arm_equivalent("Standard_B2ms") == "Standard_B2ps_v2"
    assert prev_gen_successor("Standard_D4s_v3")
    assert not prev_gen_successor("Standard_D4s_v5")
    assert not prev_gen_successor("Standard_F8s_v2")


def test_parse_resource_id():
    p = parse_resource_id("/subscriptions/s/resourceGroups/RG/providers/Microsoft.Storage/storageAccounts/a/"
                          "blobServices/default/containers/c")
    assert p == {"subscription": "s", "resource_group": "RG", "name": "c",
                 "type": "microsoft.storage/storageaccounts/blobservices/containers"}


@pytest.mark.parametrize("ts", [
    "2026-08-05T23:30:10.0000000+00:00",  # Azure: 7 fractional digits
    "2026-08-05T23:30:10.1234567Z",
    "2026-08-05T23:30:10.5Z",
    "2026-08-05T23:30:10Z",
])
def test_parse_iso_handles_azure_timestamps(ts):
    from azure_waste_radar.common import parse_iso
    d = parse_iso(ts)
    assert (d.year, d.second, d.utcoffset().total_seconds()) == (2026, 10, 0)
