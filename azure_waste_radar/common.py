"""Shared helpers for azure-waste-radar.

All Azure access goes through `AzureClient`: plain ARM REST calls authenticated
with azure-identity's DefaultAzureCredential (az login, env service principal,
managed identity, workload identity, VS Code ...). No dependency on the `az`
CLI being on PATH.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import time
from typing import Any, Iterable, Iterator
from urllib.parse import quote

ARM = "https://management.azure.com"

_FRAC_RE = re.compile(r"\.(\d+)")


def parse_iso(ts: str) -> dt.datetime:
    """Parse an Azure ISO-8601 timestamp on any supported Python.

    Azure emits 'Z' suffixes and up to 7 fractional digits, which
    `datetime.fromisoformat` only accepts from Python 3.11.
    """
    ts = _FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), ts.replace("Z", "+00:00"), count=1)
    return dt.datetime.fromisoformat(ts)
ARM_SCOPE = "https://management.azure.com/.default"
STORAGE_SCOPE = "https://storage.azure.com/.default"

API = {
    "subscriptions": "2022-12-01",
    "resourcegroups": "2021-04-01",
    "compute": "2023-07-01",        # virtualMachines / virtualMachineScaleSets
    "disks": "2023-04-02",          # disks / snapshots
    "storage": "2023-01-01",
    "aks": "2024-02-01",
    "metrics": "2023-10-01",
    "cost": "2023-11-01",
}


class AzureError(RuntimeError):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} for {url}: {body}")
        self.status = status
        self.url = url
        self.body = body


class NotFound(AzureError):
    pass


def _retry_after(resp, attempt: int) -> float:
    """Honor Retry-After and Cost Management's x-ms-ratelimit-*-retry-after headers."""
    waits = []
    for k, v in resp.headers.items():
        if k.lower().endswith("retry-after"):
            try:
                waits.append(float(v))
            except ValueError:
                pass
    return min(max(waits) if waits else 2 ** attempt, 120)


class AzureClient:
    """Thin ARM / storage data-plane REST client with token caching and retries."""

    def __init__(self, credential=None, timeout: int = 60):
        if credential is None:
            from azure.identity import DefaultAzureCredential
            credential = DefaultAzureCredential(exclude_interactive_browser_credential=True)
        import requests
        self.credential = credential
        self.http = requests.Session()
        self.timeout = timeout
        self._tokens: dict[str, Any] = {}

    def _token(self, scope: str) -> str:
        tok = self._tokens.get(scope)
        if tok is None or tok.expires_on - 300 < time.time():
            tok = self.credential.get_token(scope)
            self._tokens[scope] = tok
        return tok.token

    def request(self, method: str, url: str, *, params: dict | None = None,
                json_body: Any = None, scope: str = ARM_SCOPE,
                headers: dict | None = None, raw: bool = False, retries: int = 6):
        if url.startswith("/"):
            url = ARM + url
        for attempt in range(retries):
            h = {"Authorization": f"Bearer {self._token(scope)}", **(headers or {})}
            r = self.http.request(method, url, params=params, json=json_body,
                                  headers=h, timeout=self.timeout)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(_retry_after(r, attempt))
                continue
            if r.status_code == 404:
                raise NotFound(404, url, r.text[:300])
            if r.status_code >= 400:
                raise AzureError(r.status_code, url, r.text[:500])
            if raw:
                return r
            return r.json() if r.content else {}
        raise AzureError(429, url, "retries exhausted")

    def get(self, path: str, api_version: str, **params) -> dict:
        return self.request("GET", path, params={"api-version": api_version, **params})

    def post(self, path: str, api_version: str, body: dict) -> dict:
        return self.request("POST", path, params={"api-version": api_version}, json_body=body)

    def list(self, path: str, api_version: str, **params) -> Iterator[dict]:
        """GET a collection and follow nextLink."""
        body = self.get(path, api_version, **params)
        while True:
            yield from body.get("value", [])
            nxt = body.get("nextLink")
            if not nxt:
                return
            body = self.request("GET", nxt)


# ---------------------------------------------------------------- subscriptions

def resolve_subscriptions(client: AzureClient, requested: list[str] | None) -> list[dict]:
    """Return [{id, name}] for requested subscription ids/names, or every enabled one."""
    subs = [{"id": s["subscriptionId"], "name": s.get("displayName", "")}
            for s in client.list("/subscriptions", API["subscriptions"])
            if s.get("state", "Enabled") == "Enabled"]
    if not requested:
        return subs
    want = {r.lower() for r in requested}
    picked = [s for s in subs if s["id"].lower() in want or s["name"].lower() in want]
    missing = want - {s["id"].lower() for s in picked} - {s["name"].lower() for s in picked}
    # Allow ids the identity can query but that list() didn't return (e.g. scoped SP).
    picked += [{"id": m, "name": ""} for m in missing if re.fullmatch(r"[0-9a-f-]{36}", m)]
    return picked


def resource_group_tags(client: AzureClient, sub_id: str) -> dict[str, dict]:
    """lowercased resource-group name -> tags (used for environment resolution)."""
    try:
        return {rg["name"].lower(): rg.get("tags") or {}
                for rg in client.list(f"/subscriptions/{sub_id}/resourcegroups",
                                      API["resourcegroups"])}
    except AzureError:
        return {}


# ---------------------------------------------------------------- resource ids

def parse_resource_id(rid: str) -> dict[str, str]:
    parts = [p for p in (rid or "").split("/") if p]
    low = [p.lower() for p in parts]
    out = {"subscription": "", "resource_group": "", "type": "", "name": parts[-1] if parts else ""}
    if "subscriptions" in low and low.index("subscriptions") + 1 < len(parts):
        out["subscription"] = parts[low.index("subscriptions") + 1]
    if "resourcegroups" in low and low.index("resourcegroups") + 1 < len(parts):
        out["resource_group"] = parts[low.index("resourcegroups") + 1]
    if "providers" in low:
        tail = parts[low.index("providers") + 1:]
        if len(tail) >= 2:
            out["type"] = "/".join([tail[0]] + tail[1::2]).lower()
    return out


def norm_id(rid: str | None) -> str:
    return (rid or "").rstrip("/").lower()


# ---------------------------------------------------------------- tags / scope / env

def tag_get(tags: dict | None, *keys: str) -> str:
    """Case-insensitive tag lookup; first key that exists wins."""
    low = {k.lower(): v for k, v in (tags or {}).items()}
    for k in keys:
        if k.lower() in low and low[k.lower()] not in (None, ""):
            return str(low[k.lower()])
    return ""


def classify_scope(tags: dict | None, scope_prefix: str) -> str:
    """Remediation scope from tags (same rules as aws-waste-radar). Never used for detection."""
    matching = {k: v for k, v in (tags or {}).items() if k.upper().startswith(scope_prefix.upper())}
    if not matching:
        return "NEEDS_CLASSIFICATION"
    blob = " ".join(f"{k}={v}" for k, v in matching.items()).lower()
    for hint in ("customer", "tenant", "data_plane", "dataplane", "db_server", "database"):
        if hint in blob:
            return "CUSTOMER_DB (do not touch)"
    return "SERVICES/LOGS (safe to remediate)"


DEFAULT_ENV_TAG_KEYS = ("environment", "env", "stage", "app-environment")

_ENV_PATTERNS = [
    # staging first so "pre-prod" isn't read as prod
    ("staging", r"staging|stage|stg|preprod|pre-prod|uat"),
    ("prod", r"prod|prd|production|live"),
    ("qa", r"qa|test|tst"),
    ("dev", r"dev|develop|development"),
    ("sandbox", r"sandbox|sbx|poc|demo|lab"),
]


def env_from_name(name: str | None) -> str:
    """Infer environment from a name token (rg-prod-eus, payments-stg, devstore01...)."""
    s = (name or "").lower()
    if not s:
        return ""
    for env, pat in _ENV_PATTERNS:
        if re.search(rf"(^|[^a-z])({pat})([^a-z]|$)", s):
            return env
    # storage account names can't contain separators: fall back to prefix/suffix match
    for env, pat in _ENV_PATTERNS:
        if re.search(rf"^({pat})|({pat})(\d*)$", s):
            return env
    # Azure naming convention prefixes storage accounts with st/sa: stdevdata, saprodlogs
    if s[:2] in ("st", "sa") and len(s) > 4:
        for env, pat in _ENV_PATTERNS:
            if re.match(rf"({pat})", s[2:]):
                return env
    return ""


def normalize_env(value: str) -> str:
    return env_from_name(value) or (value or "").strip().lower()


def resolve_environment(candidates: Iterable[tuple[str, str]]) -> tuple[str, str]:
    """Take (source, value) pairs in priority order; return first non-empty (env, source)."""
    for source, value in candidates:
        if value:
            return normalize_env(value), source
    return "unknown", ""


# ---------------------------------------------------------------- metrics

def metric_series(client: AzureClient, resource_id: str, metrics: list[str], days: int,
                  aggregation: str = "Maximum", interval: str = "PT1H",
                  timespan_end: dt.datetime | None = None) -> dict[str, list[tuple[dt.datetime, float]]]:
    """Azure Monitor platform metrics (free) -> {metric: [(ts, value), ...]}."""
    end = timespan_end or dt.datetime.now(dt.timezone.utc)
    start = end - dt.timedelta(days=days)
    body = client.get(
        f"{resource_id}/providers/Microsoft.Insights/metrics", API["metrics"],
        metricnames=",".join(metrics),
        timespan=f"{start:%Y-%m-%dT%H:%M:%SZ}/{end:%Y-%m-%dT%H:%M:%SZ}",
        interval=interval, aggregation=aggregation)
    out: dict[str, list] = {}
    key = aggregation.lower()
    for m in body.get("value", []):
        name = m.get("name", {}).get("value", "")
        pts = []
        for ts in m.get("timeseries", []):
            for d in ts.get("data", []):
                if d.get(key) is not None:
                    pts.append((parse_iso(d["timeStamp"]),
                                float(d[key])))
        out[name] = pts
    return out


def peak(points: list[tuple[Any, float]] | None) -> float | None:
    return max((v for _, v in points), default=None) if points else None


def hourly_profile(points: list[tuple[dt.datetime, float]], tz_offset: int = 0) -> list[float | None]:
    buckets: dict[int, list[float]] = {h: [] for h in range(24)}
    for ts, v in points:
        buckets[(ts.hour + tz_offset) % 24].append(v)
    return [(sum(b) / len(b) if b else None) for b in (buckets[h] for h in range(24))]


# ---------------------------------------------------------------- output

def write_csv(path: str, rows: Iterable[dict], fieldnames: list[str]) -> int:
    rows = list(rows)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return len(rows)


def write_json(path: str, rows: Any) -> int:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(rows, f, indent=2, default=str)
    return len(rows) if isinstance(rows, list) else 1


def write_outputs(output_dir: str, name: str, rows: list[dict], fieldnames: list[str]) -> int:
    """Write a result set as both CSV and JSON."""
    rows = list(rows)
    write_csv(f"{output_dir}/{name}.csv", rows, fieldnames)
    write_json(f"{output_dir}/{name}.json", rows)
    return len(rows)


_COMBINED_SOURCES = [
    ("storage_snapshots", "storage", "snapshot", "snapshot_id", lambda r: r.get("finding", "")),
    ("storage_premium_v2", "storage", "disk", "disk_id",
     lambda r: f"TARGET={r.get('recommended_sku', '')}" if r.get("recommended_sku") else "NO_CHANGE"),
    ("storage_k8s_pvc_volumes", "storage", "pvc", "volume_id", lambda r: r.get("findings") or "PVC_VOLUME"),
    ("storage_unattached_disks", "storage", "disk", "disk_id", lambda r: "UNATTACHED"),
    ("storage_blob_lifecycle", "storage", "storage_account", "account_id", lambda r: r.get("finding", "")),
    ("vm_findings", "compute", "vm", "resource_id", lambda r: r.get("findings", "")),
    ("storage_spend_items", "spend", "storage_item", "item_id",
     lambda r: r.get("findings") or f"SPEND:{r.get('category', '')}"),
    ("billing_daily", "billing", "cost", "date", lambda r: "DAILY_COST"),
    ("billing_by_service", "billing", "cost", "service", lambda r: "SERVICE_COST"),
]

COMBINED_FIELDS = ["category", "source", "resource_type", "resource_id",
                   "name", "finding", "scope", "details"]


def write_combined(output_dir: str) -> int:
    """Merge every per-check result written this run into findings.csv + findings.json."""
    records = []
    for basename, category, rtype, id_field, finding_fn in _COMBINED_SOURCES:
        path = f"{output_dir}/{basename}.json"
        if not os.path.exists(path):
            continue
        with open(path) as f:
            rows = json.load(f)
        for r in rows:
            promoted = {id_field, "name", "scope"}
            records.append({
                "category": category,
                "source": basename,
                "resource_type": rtype,
                "resource_id": r.get(id_field, ""),
                "name": r.get("name", ""),
                "finding": finding_fn(r),
                "scope": r.get("scope", ""),
                "details": {k: v for k, v in r.items() if k not in promoted},
            })
    write_json(f"{output_dir}/findings.json", records)
    csv_rows = [{**rec, "details": json.dumps(rec["details"], default=str, sort_keys=True)}
                for rec in records]
    write_csv(f"{output_dir}/findings.csv", csv_rows, COMBINED_FIELDS)
    return len(records)


def gib(n_bytes: float | int | None) -> float | str:
    return "" if n_bytes in (None, "") else round(float(n_bytes) / 2 ** 30, 2)


def enc(s: str) -> str:
    return quote(s, safe="")
