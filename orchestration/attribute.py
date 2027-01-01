"""Attach who created each top finding, from the free 90-day CloudTrail event history."""

import json
import os
import time
from datetime import datetime, timedelta, timezone

from botocore.config import Config as ClientConfig

from delivery.s3_archiver import archive_json
from orchestration.run_artifacts import (
    SMALL_MAX_BYTES,
    load_json,
    ranked_findings,
    run_base,
)
from utils.aws_factory import get_client
from utils.logging_config import bind_log_context, setup_logging
from utils.run_store import is_transient_stage_error
from utils.schema import field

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
LAUNCH_WINDOW = timedelta(minutes=5)
MIN_INTERVAL = 0.5  # LookupEvents allows about 2 requests/second per account and region.
MAX_PAGES = 3
# No hidden SDK retries: every request must go through the pacer and its deadline.
CLIENT_CONFIG = ClientConfig(
    connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 1}
)


class _Pacer:
    """Spaces requests out, and never sleeps past the deadline."""

    def __init__(self, sleep=time.sleep, clock=time.monotonic, deadline=float("inf")):
        self.sleep, self.clock, self.deadline, self.last = sleep, clock, deadline, None

    def pause(self, seconds):
        """Sleep if it fits in the remaining budget; False means the budget is spent."""
        if self.clock() + seconds >= self.deadline:
            return False
        if seconds > 0:
            self.sleep(seconds)
        return True

    def wait(self):
        since = MIN_INTERVAL if self.last is None else self.clock() - self.last
        if not self.pause(max(0, MIN_INTERVAL - since)):
            return False
        self.last = self.clock()
        return True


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


def _unresolved(reason, exhausted):
    """history_exhausted tells readers whether "not found" is evidence or just a stop."""
    return {"attribution": reason, "history_exhausted": exhausted}


def lookup(client, row, pacer, now):
    """One finding's creation event, or an explicit reason it is unknown."""
    names = CREATE_EVENTS.get(row.get("type"))
    if not names:
        return _unresolved("unsupported resource type", False)
    start = now - timedelta(days=HISTORY_DAYS)
    result = _search(client, row, str(row["id"]), names, pacer, start, now)
    instance_id, created = field(row, "instance_id"), field(row, "created_at")
    if (
        row["type"] == "EBS" and instance_id and created
        and result["attribution"] == "not found in 90-day history"
    ):
        # A disk made by a launch is recorded only under the instance. The time window keeps
        # a disk that was attached later from being credited to whoever launched the server.
        created = datetime.fromisoformat(created)
        return _search(
            client, row, instance_id, {"RunInstances"}, pacer,
            created - LAUNCH_WINDOW, created + LAUNCH_WINDOW,
        )
    return result


def _search(client, row, name, names, pacer, start, end):
    """The first event called one of `names` for one resource name, between two times."""
    token = None
    for _ in range(MAX_PAGES):
        params = {
            "LookupAttributes": [
                {"AttributeKey": "ResourceName", "AttributeValue": name}
            ],
            "StartTime": start,
            "EndTime": end,
            "MaxResults": 50,
        }
        if token:
            params["NextToken"] = token
        for attempt in range(3):
            if not pacer.wait():
                return _unresolved("incomplete (time budget)", False)
            try:
                response = client.lookup_events(**params)
                break
            except Exception as exc:
                if not is_transient_stage_error(exc):
                    raise
                if attempt == 2:
                    return _unresolved("unavailable (throttled or service error)", False)
                if not pacer.pause(2**attempt):
                    return _unresolved("incomplete (time budget)", False)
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
    else:
        return _unresolved("incomplete (page limit reached)", False)
    age = row.get("age_days")
    if isinstance(age, (int, float)) and age > HISTORY_DAYS:
        return _unresolved("unavailable (beyond 90-day history)", True)
    return _unresolved("not found in 90-day history", True)


def attribute(rows, client, cap, pacer=None, now=None):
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
        entry.update(
            _unresolved("skipped (cap)", False)
            if index >= cap
            else lookup(client, row, pacer, now)
        )
        entries.append(entry)
    return entries


def _output(key, entries):
    resolved = sum(
        e.get("attribution") == "found" or e.get("history_exhausted") is True
        for e in entries
    )
    return {
        "key": key,
        "status": "complete" if resolved == len(entries) else "partial",
        "found": sum(e.get("attribution") == "found" for e in entries),
        "entries": len(entries),
    }


def handler(event, context):
    bind_log_context(run_id=event.get("run_id"), account_id=event.get("account_id"))
    s3 = get_client("s3")
    key = run_base(event) + "/attribution.json"
    # Artifacts are write-once; a retried invocation reuses the first attempt's lookups.
    existing = load_json(s3, os.environ["REPORT_BUCKET"], key, SMALL_MAX_BYTES)
    if existing is not None:
        return _output(key, existing.get("entries", []))
    rows = ranked_findings(s3, event)
    cap = int(os.getenv("ATTRIBUTION_MAX_LOOKUPS", "50"))
    # The reserve covers one in-flight request (11 s at most) plus the artifact write.
    pacer = _Pacer(
        deadline=time.monotonic() + context.get_remaining_time_in_millis() / 1000 - 20
    )
    client = get_client("cloudtrail", config=CLIENT_CONFIG)
    entries = attribute(rows, client, cap, pacer)
    archive_json(
        {"run_id": event["run_id"], "history_days": HISTORY_DAYS, "entries": entries},
        key,
    )
    output = _output(key, entries)
    logger.info("Attribution %(status)s: %(found)d of %(entries)d found", output)
    return output
