"""Deterministic triage: how to act on a finding, and which finding to act on first.

Nothing here calls AWS. Commands are text for a person to review and run.
"""

import re

from utils.schema import field

# An identifier that is not plainly safe to paste into a shell gets no command.
SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")
UNDO_POINTS = {"yes": 2, "with backup": 1, "no": 0}
COST_BANDS = ((100, 4, "very high"), (25, 3, "high"), (5, 2, "moderate"), (0.01, 1, "low"))


def _final_snapshot(rid):
    return f"{rid}-waste-hunter-final"


def plan(resource):
    """Checks to do first, exact commands, and whether the action can be undone."""
    kind, rid = resource.get("type"), str(resource.get("id") or "")
    reason, region = str(resource.get("reason") or ""), resource.get("region")
    checks, commands, undo, undo_note = [], [], "no", "Unknown resource type; review by hand."
    if kind == "EBS":
        checks = ["Confirm no one needs the data or plans to reattach the volume."]
        commands = [f"aws ec2 create-snapshot --volume-id {rid}",
                    f"aws ec2 delete-volume --volume-id {rid}"]
        if reason == "attached-to-stopped-instance":
            checks.append("The stopped instance cannot start again without its root volume.")
            commands.insert(1, f"aws ec2 detach-volume --volume-id {rid}")
        undo, undo_note = "with backup", "Restore from the snapshot. Wait until it is completed before deleting."
    elif kind == "EC2":
        checks = ["Confirm the workload is not seasonal, standby or batch.",
                  "Instance store data and an auto-assigned public IP are lost on stop."]
        if field(resource, "purchasing") == "spot":
            checks.append("A one-time Spot instance cannot be stopped, only terminated.")
        commands = [f"aws ec2 stop-instances --instance-ids {rid}"]
        undo, undo_note = "yes", "Start it again. Its EBS volumes are still billed while stopped."
    elif kind == "EIP":
        checks = ["Check DNS records, partner allowlists and failover plans for this address."]
        flag = "--allocation-id" if rid.startswith("eipalloc-") else "--public-ip"
        commands = [f"aws ec2 release-address {flag} {rid}"]
        undo_note = "The address goes back to AWS and usually cannot be recovered."
    elif kind == "SNAPSHOT":
        checks = ["Check retention rules, and other accounts or regions that may restore from it."]
        commands = [f"aws ec2 delete-snapshot --snapshot-id {rid}"]
        undo_note = "Permanent, unless a Recycle Bin retention rule covers snapshots."
    elif kind == "RDS_CLUSTER":
        checks = ["Delete the cluster's member instances first.", "Confirm the retention requirement."]
        commands = [f"aws rds delete-db-cluster --db-cluster-identifier {rid} "
                    f"--final-db-snapshot-identifier {_final_snapshot(rid)}"]
        undo, undo_note = "with backup", "Restore from the final snapshot, which is billed as storage."
    elif kind == "RDS_INSTANCE":
        undo, undo_note = "with backup", "Restore from the final snapshot, which is billed as storage."
        if str(field(resource, "engine") or "").startswith("aurora") or field(resource, "parent_id"):
            checks = ["This is a cluster member: decide for the whole cluster, not this instance."]
            undo_note = "Depends on the cluster-level action you choose."
        elif reason == "stopped":
            checks = ["Confirm the retention requirement. AWS restarts a stopped instance after seven days."]
            commands = [f"aws rds delete-db-instance --db-instance-identifier {rid} "
                        f"--final-db-snapshot-identifier {_final_snapshot(rid)}"]
        else:
            checks = ["Confirm no scheduled job connects outside the measured week.",
                      "Instances with read replicas cannot be stopped. AWS restarts others after seven days."]
            commands = [f"aws rds stop-db-instance --db-instance-identifier {rid}"]
            undo, undo_note = "yes", "Start it again. Storage is still billed while stopped."
    elif kind == "ELB":
        checks = ["Check DNS records, listeners and target groups that depend on it."]
        if resource.get("arn"):
            commands = [f"aws elbv2 delete-load-balancer --load-balancer-arn {resource['arn']}"]
        else:
            commands = [f"aws elb delete-load-balancer --load-balancer-name {rid}"]
        undo_note = "A replacement gets a different DNS name."
    named = [rid, str(region or ""), *([str(resource["arn"])] if resource.get("arn") else [])]
    if not all(SAFE.fullmatch(value) for value in named):
        commands = []
    return {
        "checks": checks,
        "commands": [f"{command} --region {region}" for command in commands],
        "undo": undo,
        "undo_note": undo_note,
        "owner": owner(resource),
    }


def owner(resource):
    return str((resource.get("tags") or {}).get("owner") or "").strip() or None


def _score(resource):
    """Points out of 10, with the facts behind them. No money figures: the AI sees these."""
    cost = resource.get("monthly_cost")
    cost_points, band = 0, "cost unknown"
    if isinstance(cost, (int, float)):
        band = "negligible monthly cost"
        for floor, points, label in COST_BANDS:
            if cost >= floor:
                cost_points, band = points, f"{label} monthly cost"
                break
    observed = resource.get("reason") in {
        "unattached-available", "attached-to-stopped-instance", "unattached", "stopped",
    }
    undo = plan(resource)["undo"]
    age = resource.get("age_days")
    age_points, aged = 0, "age unknown"
    if isinstance(age, (int, float)):
        age_points = 2 if age >= 90 else 1 if age >= 30 else 0
        aged = ("recent", "over a month old", "over three months old")[age_points]
    points = {
        "cost": cost_points,
        "evidence": 2 if observed else 1,
        "undo": UNDO_POINTS[undo],
        "age": age_points,
    }
    return {
        "score": sum(points.values()),
        "points": points,
        "factors": [
            band,
            "unused state observed directly" if observed else "inferred from usage or references",
            {"yes": "easy to undo", "with backup": "can be undone from a backup",
             "no": "cannot be undone"}[undo],
            aged,
        ],
    }


def prioritize(resources):
    """Copies in act-first order, each with its rank, score and reasons."""
    scored = [{**r, "priority": _score(r)} for r in resources]
    scored.sort(key=lambda r: (
        -r["priority"]["score"],
        -(r["monthly_cost"] if isinstance(r.get("monthly_cost"), (int, float)) else 0),
        str(r.get("resource_key") or r.get("id")),
    ))
    for rank, row in enumerate(scored, 1):
        row["priority"]["rank"] = rank
    return scored
