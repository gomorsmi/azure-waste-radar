"""Kubernetes side of the PVC join (read-only, via the user's kubectl/kubeconfig).

For each kube context we collect:
  PV  -> Azure backing (disk ARM id | storage account + file share | account + blob container)
  PVC -> namespace, storage class, requested size, phase
  pod -> PVC mounts, resolved up the owner chain to Deployment / StatefulSet /
         DaemonSet / CronJob (ReplicaSet and Job are hops, not owners)
  kubelet stats/summary -> actual bytes used per PVC (needs nodes/proxy get)
  namespace labels -> environment

Azure's APIs only know capacity and which PVC created a disk; this is what lets the
report say "this $ is deployment X in namespace Y, using Z of W GiB".
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field

AZURE_DISK_DRIVERS = {"disk.csi.azure.com"}
AZURE_FILE_DRIVERS = {"file.csi.azure.com"}
AZURE_BLOB_DRIVERS = {"blob.csi.azure.com"}


class KubeError(RuntimeError):
    pass


@dataclass
class PvcInfo:
    cluster: str
    namespace: str
    pvc: str
    pv: str = ""
    storage_class: str = ""
    requested_gib: float | None = None
    phase: str = ""
    pv_phase: str = ""
    reclaim_policy: str = ""
    driver: str = ""
    backing_kind: str = ""        # disk | file | blob | other
    backing_key: str = ""         # see backing_key_* helpers
    workloads: list[str] = field(default_factory=list)   # ["Deployment/api", ...]
    used_bytes: float | None = None
    capacity_bytes: float | None = None
    namespace_labels: dict = field(default_factory=dict)


def backing_key_disk(disk_id: str) -> str:
    return "disk:" + disk_id.rstrip("/").lower()


def backing_key_share(account: str, share: str) -> str:
    return f"file:{account.lower()}/{share.lower()}"


def backing_key_container(account: str, container: str) -> str:
    return f"blob:{account.lower()}/{container.lower()}"


def _kubectl(context: str, args: list[str], timeout: int = 180) -> dict:
    cmd = ["kubectl", "--context", context, *args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise KubeError(f"timeout: {' '.join(cmd)}") from exc
    if r.returncode != 0:
        raise KubeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout or "{}")


def list_contexts() -> list[str]:
    if not shutil.which("kubectl"):
        return []
    r = subprocess.run(["kubectl", "config", "get-contexts", "-o", "name"],
                       capture_output=True, text=True)
    return [c for c in r.stdout.split() if c]


def _qty_to_gib(q: str | None) -> float | None:
    if not q:
        return None
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50,
             "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15}
    for u in sorted(units, key=len, reverse=True):
        if q.endswith(u):
            return round(float(q[: -len(u)]) * units[u] / 2**30, 2)
    try:
        return round(float(q) / 2**30, 2)
    except ValueError:
        return None


def _pv_backing(pv: dict) -> tuple[str, str, str]:
    """(driver, kind, key) for an Azure-backed PV, incl. legacy in-tree volumes."""
    spec = pv.get("spec") or {}
    csi = spec.get("csi")
    if csi:
        drv = csi.get("driver", "")
        handle = csi.get("volumeHandle", "")
        attrs = csi.get("volumeAttributes") or {}
        if drv in AZURE_DISK_DRIVERS:
            return drv, "disk", backing_key_disk(handle)
        if drv in AZURE_FILE_DRIVERS or drv in AZURE_BLOB_DRIVERS:
            # volumeHandle: {rg}#{account}#{share|container}#... ; attributes win when set
            parts = handle.split("#")
            acct = attrs.get("storageAccount") or attrs.get("storageaccount") or (parts[1] if len(parts) > 2 else "")
            if drv in AZURE_FILE_DRIVERS:
                name = attrs.get("shareName") or attrs.get("sharename") or (parts[2] if len(parts) > 2 else "")
                return drv, "file", backing_key_share(acct, name)
            name = attrs.get("containerName") or attrs.get("containername") or (parts[2] if len(parts) > 2 else "")
            return drv, "blob", backing_key_container(acct, name)
        return drv, "other", ""
    if spec.get("azureDisk"):
        return "kubernetes.io/azure-disk", "disk", backing_key_disk(spec["azureDisk"].get("diskURI", ""))
    if spec.get("azureFile"):
        # in-tree azureFile only names the secret, not the account: join by share name
        return "kubernetes.io/azure-file", "file", backing_key_share("*", spec["azureFile"].get("shareName", ""))
    return "", "other", ""


def _owner(obj: dict) -> tuple[str, str] | None:
    for ref in (obj.get("metadata") or {}).get("ownerReferences") or []:
        if ref.get("controller", True):
            return ref.get("kind", ""), ref.get("name", "")
    return None


def collect_cluster(context: str, usage: bool = True, verbose: bool = True) -> tuple[list[PvcInfo], list[str]]:
    errors: list[str] = []
    pvs = _kubectl(context, ["get", "pv", "-o", "json"]).get("items", [])
    pvcs = _kubectl(context, ["get", "pvc", "-A", "-o", "json"]).get("items", [])
    pods = _kubectl(context, ["get", "pods", "-A", "-o", "json"]).get("items", [])
    nss: dict[str, dict] = {}
    try:
        nss = {n["metadata"]["name"]: (n["metadata"].get("labels") or {})
               for n in _kubectl(context, ["get", "namespaces", "-o", "json"]).get("items", [])}
    except KubeError as exc:
        errors.append(str(exc))
    rs_owner: dict[tuple[str, str], tuple[str, str]] = {}
    for kind in ("replicasets", "jobs"):
        try:
            for o in _kubectl(context, ["get", kind, "-A", "-o", "json"]).get("items", []):
                own = _owner(o)
                if own:
                    rs_owner[(o["metadata"]["namespace"], o["metadata"]["name"])] = own
        except KubeError as exc:
            errors.append(str(exc))

    pv_by_name = {p["metadata"]["name"]: p for p in pvs}
    infos: dict[tuple[str, str], PvcInfo] = {}
    for c in pvcs:
        md, spec, st = c["metadata"], c.get("spec") or {}, c.get("status") or {}
        info = PvcInfo(
            cluster=context, namespace=md["namespace"], pvc=md["name"],
            pv=spec.get("volumeName", ""),
            storage_class=spec.get("storageClassName") or "",
            requested_gib=_qty_to_gib(((spec.get("resources") or {}).get("requests") or {}).get("storage")),
            phase=st.get("phase", ""),
            namespace_labels=nss.get(md["namespace"], {}),
        )
        pv = pv_by_name.get(info.pv)
        if pv:
            info.driver, info.backing_kind, info.backing_key = _pv_backing(pv)
            info.pv_phase = (pv.get("status") or {}).get("phase", "")
            info.reclaim_policy = (pv.get("spec") or {}).get("persistentVolumeReclaimPolicy", "")
            cap = ((pv.get("spec") or {}).get("capacity") or {}).get("storage")
            info.requested_gib = _qty_to_gib(cap) or info.requested_gib
        infos[(info.namespace, info.pvc)] = info

    # PVs with no live claim (Released / Available) still bill: surface them too
    claimed = {i.pv for i in infos.values()}
    for p in pvs:
        name = p["metadata"]["name"]
        if name in claimed:
            continue
        ref = (p.get("spec") or {}).get("claimRef") or {}
        drv, kind, key = _pv_backing(p)
        infos[("", f"pv/{name}")] = PvcInfo(
            cluster=context, namespace=ref.get("namespace", ""),
            pvc=ref.get("name", "") or f"(no claim: {name})", pv=name,
            storage_class=(p.get("spec") or {}).get("storageClassName") or "",
            requested_gib=_qty_to_gib(((p.get("spec") or {}).get("capacity") or {}).get("storage")),
            phase="(claim deleted)", pv_phase=(p.get("status") or {}).get("phase", ""),
            reclaim_policy=(p.get("spec") or {}).get("persistentVolumeReclaimPolicy", ""),
            driver=drv, backing_kind=kind, backing_key=key,
            namespace_labels=nss.get(ref.get("namespace", ""), {}))

    for pod in pods:
        if (pod.get("status") or {}).get("phase") in ("Succeeded", "Failed"):
            continue
        ns = pod["metadata"]["namespace"]
        owner = _owner(pod) or ("Pod", pod["metadata"]["name"])
        hops = 0
        while owner[0] in ("ReplicaSet", "Job") and (ns, owner[1]) in rs_owner and hops < 3:
            owner, hops = rs_owner[(ns, owner[1])], hops + 1
        label = f"{owner[0]}/{owner[1]}"
        for v in (pod.get("spec") or {}).get("volumes") or []:
            claim = (v.get("persistentVolumeClaim") or {}).get("claimName")
            info = infos.get((ns, claim)) if claim else None
            if info and label not in info.workloads:
                info.workloads.append(label)

    if usage:
        nodes: list[dict] = []
        try:
            nodes = _kubectl(context, ["get", "nodes", "-o", "json"]).get("items", [])
        except KubeError as exc:
            errors.append(str(exc))
        for n in nodes:
            name = n["metadata"]["name"]
            try:
                summ = _kubectl(context, ["get", "--raw", f"/api/v1/nodes/{name}/proxy/stats/summary"])
            except (KubeError, json.JSONDecodeError) as exc:
                errors.append(f"stats/summary {name}: {exc}")
                if "forbidden" in str(exc).lower():
                    errors.append("PVC usage needs RBAC 'get nodes/proxy'; skipping usage for this cluster")
                    break
                continue
            for p in summ.get("pods", []):
                for vol in p.get("volume") or []:
                    ref = vol.get("pvcRef")
                    info = infos.get((ref.get("namespace"), ref.get("name"))) if ref else None
                    if info and vol.get("usedBytes") is not None:
                        info.used_bytes = vol["usedBytes"]
                        info.capacity_bytes = vol.get("capacityBytes")

    if verbose:
        n_az = sum(1 for i in infos.values() if i.backing_kind in ("disk", "file", "blob"))
        n_used = sum(1 for i in infos.values() if i.used_bytes is not None)
        print(f"[k8s] {context}: pvcs={len(pvcs)} azure-backed={n_az} with-usage={n_used}"
              + (f" errors={len(errors)}" if errors else ""))
    return list(infos.values()), errors


def collect(contexts: list[str], usage: bool = True, verbose: bool = True) -> tuple[list[PvcInfo], list[str]]:
    all_infos: list[PvcInfo] = []
    errors: list[str] = []
    if contexts and not shutil.which("kubectl"):
        return [], ["kubectl not found on PATH; skipping Kubernetes join"]
    for ctx in contexts:
        try:
            infos, errs = collect_cluster(ctx, usage=usage, verbose=verbose)
            all_infos += infos
            errors += [f"{ctx}: {e}" for e in errs]
        except KubeError as exc:
            errors.append(f"{ctx}: {exc}")
            if verbose:
                print(f"[k8s] {ctx}: unavailable ({exc})")
    return all_infos, errors


def index_by_backing(infos: list[PvcInfo]) -> dict[str, PvcInfo]:
    """backing_key -> PvcInfo (in-tree azureFile PVs are keyed 'file:*/<share>')."""
    return {i.backing_key: i for i in infos if i.backing_key}


def lookup(index: dict[str, PvcInfo], key: str) -> PvcInfo | None:
    hit = index.get(key)
    if hit is None and key.startswith("file:") and "/" in key:
        hit = index.get("file:*/" + key.split("/", 1)[1])
    return hit
