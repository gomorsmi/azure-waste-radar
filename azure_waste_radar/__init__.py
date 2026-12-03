"""azure-waste-radar: scan Azure subscriptions for storage and compute cost-waste findings,
plus an itemized storage spend report (PVCs / blob containers / file shares / other) broken
down by environment, storage account, Kubernetes namespace and workload.

Detection is purely technical (ARM + Azure Monitor + Cost Management + kubectl). Tag
taxonomy is used only to scope remediation; untagged resources are flagged
NEEDS_CLASSIFICATION rather than excluded.
"""

__version__ = "0.1.0"
