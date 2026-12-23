"""Suppression, remediation plans and deterministic ranking."""

from datetime import date, datetime, timedelta, timezone

import pytest

import lambda_handler
from reporting.action_plan import plan, prioritize
from reporting.report_builder import build_notification, build_report
from scanner.registry import REQUIRED_DISCOVERY
from utils.config import Config
from utils.scan_context import CURRENT, SUPPRESS_REASON, SUPPRESS_UNTIL, suppression
from utils.schema import age_days, build_resource

TODAY = date(2026, 12, 1)


def finding(kind, rid, reason="", cost=1.0, **extra):
    row = build_resource(kind, rid, region="ap-south-1", reason=reason, **extra)
    return {**row, "monthly_cost": cost}


@pytest.mark.parametrize("until, reason, active, note", [
    ("2026-12-01", "migration", True, None),  # the last day still counts
    ("2026-11-30", "migration", False, "expired"),
    ("2027-01-01", "", False, "no waste-hunter:suppress-reason"),
    ("next month", "migration", False, "not a YYYY-MM-DD"),
    ("", "migration", False, "no waste-hunter:suppress-until"),
    ("", "", False, None),
])
def test_suppression_needs_a_reason_and_a_future_date(until, reason, active, note):
    got, got_note = suppression({SUPPRESS_UNTIL: until, SUPPRESS_REASON: reason}, TODAY)
    assert got is active
    assert got_note is None if note is None else note in got_note


def test_suppressed_findings_are_listed_and_do_not_make_the_run_partial(monkeypatch):
    monkeypatch.setenv("SCAN_REGION", "ap-south-1")
    until = {SUPPRESS_UNTIL: "2999-01-01", SUPPRESS_REASON: "DR standby", "owner": "team-a"}
    expired = {SUPPRESS_UNTIL: "2020-01-01", SUPPRESS_REASON: "old"}

    def scan():
        for operation in REQUIRED_DISCOVERY["scan_unattached_eips"]:
            CURRENT.get().operation(operation, "complete")
        return [finding("EIP", "eipalloc-1", "unattached", tags=until),
                finding("EIP", "eipalloc-2", "unattached", tags=expired)]

    out = lambda_handler.run_scanner("scan_unattached_eips", scan, Config.load(), "123456789012", float("inf"))
    assert out["status"] == "complete" and out["skipped_count"] == 0
    assert [f["id"] for f in out["findings"]] == ["eipalloc-2"]
    assert "expired" in out["findings"][0]["suppression_note"]
    assert out["suppressed"][0]["reason"] == "DR standby" and out["suppressed"][0]["owner"] == "team-a"
    report = build_report(out["findings"], 1.0, [], suppressed=out["suppressed"])
    assert "**EIP eipalloc-1** (unattached) until 2999-01-01" in report
    assert "suppression expired on 2020-01-01" in report


@pytest.mark.parametrize("row, undo, commands", [
    (finding("EBS", "vol-1", "unattached-available"), "with backup", ["create-snapshot", "delete-volume"]),
    (finding("EBS", "vol-1", "attached-to-stopped-instance"), "with backup",
     ["create-snapshot", "detach-volume", "delete-volume"]),
    (finding("EC2", "i-1", "idle-low-cpu-network"), "yes", ["stop-instances"]),
    (finding("EIP", "eipalloc-1", "unattached"), "no", ["release-address --allocation-id"]),
    (finding("SNAPSHOT", "snap-1"), "no", ["delete-snapshot"]),
    (finding("RDS_INSTANCE", "db", "stopped", engine="postgres"), "with backup", ["delete-db-instance"]),
    (finding("RDS_INSTANCE", "db", "idle-low-cpu-connections", engine="postgres"), "yes", ["stop-db-instance"]),
    (finding("RDS_INSTANCE", "db", "stopped", engine="aurora-mysql"), "with backup", []),
    (finding("RDS_CLUSTER", "c1", "stopped"), "with backup", ["delete-db-cluster"]),
    (finding("ELB", "lb", arn="arn:aws:elasticloadbalancing:ap-south-1:1:loadbalancer/app/lb/9"), "no",
     ["elbv2 delete-load-balancer"]),
    (finding("ELB", "lb"), "no", ["aws elb delete-load-balancer"]),
    (finding("NEW", "x"), "no", []),
])
def test_plan_per_type(row, undo, commands):
    got = plan(row)
    assert got["undo"] == undo and len(got["commands"]) == len(commands)
    for command, expected in zip(got["commands"], commands):
        assert expected in command and command.endswith("--region ap-south-1")
    if any("delete-db" in c for c in got["commands"]):
        assert "--final-db-snapshot-identifier" in got["commands"][0]


@pytest.mark.parametrize("rid", ["vol-1; rm -rf ~", "vol-1`id`", "--help", "vol-1\nid", ""])
def test_unsafe_identifier_gets_no_command(rid):
    assert plan({**finding("EBS", "vol-1"), "id": rid})["commands"] == []


def test_ranking_weighs_cost_against_evidence_undo_and_age():
    cheap = finding("EIP", "eipalloc-1", "unattached", cost=3.6)
    costly = finding("EC2", "i-1", "idle-low-cpu-network", cost=140.0)
    old = finding("EBS", "vol-old", "unattached-available", cost=8.0, age_days=120)
    new = finding("EBS", "vol-new", "unattached-available", cost=9.0, age_days=2)
    unpriced = finding("SNAPSHOT", "snap-1", cost=None, age_days=10)
    ranked = prioritize([unpriced, cheap, new, old, costly])
    assert [r["id"] for r in ranked] == ["i-1", "vol-old", "vol-new", "eipalloc-1", "snap-1"]
    assert [r["priority"]["rank"] for r in ranked] == [1, 2, 3, 4, 5]
    assert ranked[1]["priority"]["points"] == {"cost": 2, "evidence": 2, "undo": 1, "age": 2}
    assert "priority" not in cheap  # input is not mutated
    assert not any(c.isdigit() for r in ranked for f in r["priority"]["factors"] for c in f)


def test_ties_are_broken_by_cost_then_key():
    rows = [finding("EIP", i, "unattached", cost=c) for i, c in (("b", 3.6), ("a", 3.6), ("c", 4.0))]
    assert [r["id"] for r in prioritize(rows)] == ["c", "a", "b"]


def test_report_groups_by_owner_with_plans_in_rank_order():
    rows = [
        finding("SNAPSHOT", "snap-1", cost=None),
        finding("EIP", "eipalloc-1", "unattached", cost=3.6, tags={"owner": "team|a"}),
        finding("EBS", "vol-1", "unattached-available", cost=8.0, tags={"owner": "team|a"}),
    ]
    report = build_report(rows, 11.6, [])
    assert "### Owner: team\\|a (2 found, $11.60/month)" in report
    assert "### No owner tag (1 found, $0.00/month plus 1 unpriced)" in report
    assert report.index("#1 **EBS vol-1") < report.index("#2 **EIP eipalloc-1") < report.index("#3 **SNAPSHOT")
    lines = report.splitlines()
    assert "**Resources Found:** 3" in lines and "  - Location: ap-south-1" in lines
    assert "Run: `aws ec2 delete-volume --volume-id vol-1 --region ap-south-1`" in report


def test_email_lists_ranked_findings_without_the_ai():
    top = prioritize([finding("EIP", "eipalloc-1", "unattached", cost=3.6)])
    text = build_notification({"status": "ok", "suppressed_resources": 2, "top_findings": top}, "s3://b/k")
    assert "suppressed: 2" in text
    assert "1. eipalloc-1 (EIP, $3.60/mo): low monthly cost, unused state observed directly" in text


def test_age_needs_a_timezone_aware_timestamp():
    assert age_days(datetime.now(timezone.utc) - timedelta(days=3)) == pytest.approx(3, abs=0.1)
    assert age_days(None) is None and age_days(datetime(2020, 1, 1)) is None
