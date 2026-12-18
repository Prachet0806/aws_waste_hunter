"""Attach who created each top finding, from the free 90-day CloudTrail event history."""

import json
import os
import time
from datetime import datetime, timedelta, timezone

from delivery.s3_archiver import archive_json
from orchestration.run_artifacts import (
    SMALL_MAX_BYTES,
    load_json,
    ranked_findings,
    run_base,
)
from utils.aws_factory import get_client
from utils.logging_config import bind_log_context, setup_logging

logger = setup_logging(__name__)

CREATE_EVENTS = {
    "EBS": {"CreateVolume"},
    "EC2": {"RunInstances"},
    "EIP": {"AllocateAddress"},
    "SNAPSHOT": {"CreateSnapshot", "CopySnapshot"},
    "RDS_INSTANCE": {"CreateDBInstance", "RestoreDBInstanceFromDBSnapshot"},
    "RDS_CLUSTER": {"CreateDBCluster"},
    "ELB": {"CreateLoadBalancer"},
}
HISTORY_DAYS = 90
MIN_INTERVAL = 0.5  # LookupEvents allows about 2 requests/second per account and region.
MAX_PAGES = 3


class _Pacer:
    def __init__(self, sleep=time.sleep, clock=time.monotonic):
        self.sleep, self.clock, self.last = sleep, clock, None

    def wait(self):
        if self.last is not None:
            delay = MIN_INTERVAL - (self.clock() - self.last)
            if delay > 0:
                self.sleep(delay)
        self.last = self.clock()


def _source_type(detail):
    identity = detail.get("userIdentity") or {}
    agent = str(detail.get("userAgent", "")).lower()
    if identity.get("type") == "AWSService" or identity.get("invokedBy"):
        return "service"
    if "console" in agent or "signin.amazonaws.com" in agent or agent.startswith("mozilla"):
        return "console"
    if str(detail.get("sourceIPAddress", "")).endswith(".amazonaws.com"):
        return "service"
    return "cli/sdk"


def lookup(client, row, pacer, now):
    """One finding's creation event, or an explicit reason it is unknown."""
    names = CREATE_EVENTS.get(row.get("type"))
    if not names:
        return {"attribution": "unsupported resource type"}
    token, pages = None, 0
    while pages < MAX_PAGES:
        params = {
            "LookupAttributes": [
                {"AttributeKey": "ResourceName", "AttributeValue": str(row["id"])}
            ],
            "StartTime": now - timedelta(days=HISTORY_DAYS),
            "EndTime": now,
            "MaxResults": 50,
        }
        if token:
            params["NextToken"] = token
        for attempt in range(3):
            pacer.wait()
            try:
                response = client.lookup_events(**params)
                break
            except client.exceptions.ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ThrottlingException":
                    raise
                if attempt == 2:
                    return {"attribution": "unavailable (throttled)"}
                pacer.sleep(2**attempt)
        pages += 1
        for event in response.get("Events", []):
            if event.get("EventName") not in names:
                continue
            detail = json.loads(event.get("CloudTrailEvent") or "{}")
            identity = detail.get("userIdentity") or {}
            stamp = event.get("EventTime")
            return {
                "attribution": "found",
                "created_by": identity.get("arn")
                or identity.get("invokedBy")
                or identity.get("principalId")
                or event.get("Username"),
                "created_at": stamp.isoformat() if isinstance(stamp, datetime) else stamp,
                "source_ip_type": _source_type(detail),
                "event_name": event["EventName"],
            }
        token = response.get("NextToken")
        if not token:
            break
    age = row.get("age_days")
    if isinstance(age, (int, float)) and age > HISTORY_DAYS:
        return {"attribution": "unavailable (beyond 90-day history)"}
    return {"attribution": "not found in 90-day history"}


def attribute(rows, client, cap, pacer=None, now=None, deadline=float("inf")):
    pacer = pacer or _Pacer()
    now = now or datetime.now(timezone.utc)
    entries = []
    for index, row in enumerate(rows):
        entry = {
            "resource_key": row["resource_key"],
            "id": row.get("id"),
            "type": row.get("type"),
            "monthly_cost": row.get("monthly_cost"),
            "age_days": row.get("age_days"),
        }
        if index >= cap:
            entry["attribution"] = "skipped (cap)"
        elif time.monotonic() > deadline:
            entry["attribution"] = "skipped (time budget)"
        else:
            entry.update(lookup(client, row, pacer, now))
        entries.append(entry)
    return entries


def handler(event, context):
    bind_log_context(run_id=event.get("run_id"), account_id=event.get("account_id"))
    s3 = get_client("s3")
    key = run_base(event) + "/attribution.json"
    # Artifacts are write-once; a retried invocation reuses the first attempt's lookups.
    existing = load_json(s3, os.environ["REPORT_BUCKET"], key, SMALL_MAX_BYTES)
    if existing is not None:
        entries = existing.get("entries", [])
        found = sum(e.get("attribution") == "found" for e in entries)
        return {"key": key, "status": "complete", "found": found, "entries": len(entries)}
    rows = ranked_findings(s3, event)
    cap = int(os.getenv("ATTRIBUTION_MAX_LOOKUPS", "50"))
    deadline = time.monotonic() + max(
        0, context.get_remaining_time_in_millis() / 1000 - 15
    )
    entries = attribute(rows, get_client("cloudtrail"), cap, deadline=deadline)
    archive_json(
        {"run_id": event["run_id"], "history_days": HISTORY_DAYS, "entries": entries},
        key,
    )
    found = sum(e["attribution"] == "found" for e in entries)
    logger.info("Attribution complete: %d of %d found", found, len(entries))
    return {"key": key, "status": "complete", "found": found, "entries": len(entries)}
