"""Azure Cost Management queries (read-only, Microsoft.CostManagement/query).

  storage_costs()  per-ResourceId x MeterSubCategory actual cost for storage meters
                   over the window -> feeds the itemized storage spend report
  scan_billing()   daily subscription cost + per-service split (parity with
                   aws-waste-radar --billing)

Needs 'Cost Management Reader' (or Reader) on each subscription. The cost metric
column is 'Cost' on MCA / modern API versions and 'PreTaxCost' on EA / PAYG, so
both are tried.
"""

from __future__ import annotations

import datetime as dt

from .common import API, AzureClient, AzureError, write_outputs

COST_METRICS = ("Cost", "PreTaxCost")
DEFAULT_METER_CATEGORIES = ("Storage", "Azure NetApp Files")
MAX_PAGES = 200


def _window(days: int) -> dict:
    end = dt.date.today()
    start = end - dt.timedelta(days=days)
    return {"from": f"{start.isoformat()}T00:00:00+00:00",
            "to": f"{(end - dt.timedelta(days=1)).isoformat()}T23:59:59+00:00"}


def _query(client: AzureClient, scope: str, dataset: dict, days: int) -> tuple[list[dict], list[list]]:
    """Run a query (trying both cost metric names) and follow nextLink."""
    last_exc: Exception | None = None
    for metric in COST_METRICS:
        body = {"type": "ActualCost", "timeframe": "Custom", "timePeriod": _window(days),
                "dataset": {**dataset, "aggregation": {"totalCost": {"name": metric, "function": "Sum"}}}}
        url = f"{scope}/providers/Microsoft.CostManagement/query"
        try:
            resp = client.post(url, API["cost"], body)
        except AzureError as exc:
            last_exc = exc
            if exc.status == 400:
                continue           # wrong metric name for this agreement type
            raise
        props = resp.get("properties") or resp
        cols, rows = props.get("columns") or [], list(props.get("rows") or [])
        nxt, pages = props.get("nextLink"), 1
        while nxt and pages < MAX_PAGES:
            page = client.request("POST", nxt, json_body=body)
            pp = page.get("properties") or page
            rows += pp.get("rows") or []
            nxt, pages = pp.get("nextLink"), pages + 1
        return cols, rows
    raise last_exc or AzureError(400, scope, "cost query failed")


def _col(cols: list[dict], *names: str) -> int | None:
    low = [str(c.get("name", "")).lower() for c in cols]
    for n in names:
        if n.lower() in low:
            return low.index(n.lower())
    return None


def storage_costs(client: AzureClient, sub_id: str, days: int,
                  meter_categories=DEFAULT_METER_CATEGORIES) -> tuple[list[dict], str]:
    """[{resource_id, meter_category, meter_subcategory, cost}], currency."""
    dataset = {
        "granularity": "None",
        "grouping": [{"type": "Dimension", "name": "ResourceId"},
                     {"type": "Dimension", "name": "MeterSubCategory"}],
        "filter": {"dimensions": {"name": "MeterCategory", "operator": "In",
                                  "values": list(meter_categories)}},
    }
    cols, rows = _query(client, f"/subscriptions/{sub_id}", dataset, days)
    i_cost = _col(cols, "Cost", "PreTaxCost")
    i_rid, i_sub = _col(cols, "ResourceId"), _col(cols, "MeterSubCategory")
    i_cur = _col(cols, "Currency")
    out, currency = [], "USD"
    for r in rows:
        if i_cur is not None and r[i_cur]:
            currency = r[i_cur]
        out.append({"resource_id": r[i_rid] or "", "meter_subcategory": r[i_sub] or "",
                    "cost": float(r[i_cost] or 0)})
    return out, currency


def scan_billing(client: AzureClient, subs: list[dict], output_dir: str, days: int = 30,
                 verbose: bool = True) -> dict:
    summary: dict = {}
    daily: dict[str, float] = {}
    by_service: dict[str, float] = {}
    by_sub: dict[str, float] = {}
    currency = "USD"
    for s in subs:
        dataset = {"granularity": "Daily",
                   "grouping": [{"type": "Dimension", "name": "ServiceName"}]}
        try:
            cols, rows = _query(client, f"/subscriptions/{s['id']}", dataset, days)
        except AzureError as exc:
            summary.setdefault("errors", []).append(f"{s['id']}: {exc}")
            continue
        i_cost, i_date = _col(cols, "Cost", "PreTaxCost"), _col(cols, "UsageDate")
        i_svc, i_cur = _col(cols, "ServiceName"), _col(cols, "Currency")
        for r in rows:
            v = float(r[i_cost] or 0)
            d = str(r[i_date])
            d = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else d
            daily[d] = daily.get(d, 0) + v
            svc = r[i_svc] or "(none)"
            by_service[svc] = by_service.get(svc, 0) + v
            by_sub[s["id"]] = by_sub.get(s["id"], 0) + v
            if i_cur is not None and r[i_cur]:
                currency = r[i_cur]

    total = sum(daily.values())
    daily_rows = [{"date": d, "cost": round(v, 2)} for d, v in sorted(daily.items())]
    svc_rows = [{"service": k, "cost": round(v, 2),
                 "pct_of_total": round(100 * v / total, 1) if total else 0.0}
                for k, v in sorted(by_service.items(), key=lambda kv: kv[1], reverse=True)]
    write_outputs(output_dir, "billing_daily", daily_rows, ["date", "cost"])
    write_outputs(output_dir, "billing_by_service", svc_rows, ["service", "cost", "pct_of_total"])

    n = max(len(daily_rows), 1)
    summary.update({
        "currency": currency, "window_days": len(daily_rows), "window_total": round(total, 2),
        "daily_avg": round(total / n, 2),
        "by_subscription": {k: round(v, 2) for k, v in by_sub.items()},
        "top_services": [{"service": r["service"], "cost": r["cost"], "pct": r["pct_of_total"]}
                         for r in svc_rows[:5]],
    })
    if verbose:
        top = ", ".join(f"{r['service']}={r['cost']}" for r in svc_rows[:3])
        print(f"[billing] {len(daily_rows)}d total={round(total, 2)} {currency} | "
              f"daily_avg={round(total / n, 2)} | top: {top}")
    return summary
