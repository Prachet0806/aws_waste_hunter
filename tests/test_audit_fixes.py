"""Regression coverage for protected findings, replay, and evidence flags."""

import io
import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

import lambda_handler as app
from delivery import s3_archiver
from orchestration import finalize_run
from scanner.registry import SCANNER_NAMES
from utils.config import Config
from utils.scan_context import CURRENT
from utils.schema import build_resource


def _complete_scans(findings=()):
    return [
        {
            "scanner": name,
            "status": "complete",
            "discovery_complete": True,
            "findings": list(findings) if name == SCANNER_NAMES[0] else [],
            "inventory": [],
            "errors": [],
        }
        for name in SCANNER_NAMES
    ]


@pytest.mark.parametrize("excluded_tags", [None, {}])
def test_unknown_exclusion_tags_suppress_finding(excluded_tags):
    config = Config.load()
    if excluded_tags is not None:
        config = replace(config, excluded_tags=excluded_tags)

    def scan():
        scope = CURRENT.get()
        scope.operation("describe_load_balancers", "running")
        scope.operation("describe_load_balancers", "complete")
        item = build_resource("ELB", "protected-or-untagged", tags_status="unknown")
        scope.add(dict(item))
        return [item]

    result = app.run_scanner(
        "scan_unused_elb", scan, config, "123456789012", float("inf")
    )
    assert result["findings"] == []
    assert result["inventory"][0]["tags_status"] == "unknown"
    assert result["skip_reasons"][0]["reason"] == "exclusion-tags-unverified"


def test_tag_lookup_errors_remain_unknown(monkeypatch):
    from scanner import elb_scanner
    from scanner.rds_tags import fetch_tags

    class Denied:
        def list_tags_for_resource(self, **kwargs):
            raise RuntimeError("tags denied")

        def describe_tags(self, **kwargs):
            raise RuntimeError("tags denied")

    arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/a/id"
    monkeypatch.setattr(elb_scanner, "_get_elbv2_client", lambda: Denied())
    assert fetch_tags(Denied(), [arn])[arn] is None
    assert elb_scanner._get_batch_tags([arn])[arn] is None


def test_empty_scan_does_not_claim_catalog_verification(monkeypatch):
    monkeypatch.setattr(
        app, "archive_report", lambda report, key=None: key or "report.md"
    )
    monkeypatch.setattr(app, "send_report", lambda *args: "message-id")
    result = app.finalize(
        _complete_scans(), Config.load(), "123456789012", "empty", durable=False
    )
    assert result["status"] == "ok"
    assert result["pricing_status"] == "not_applicable"
    assert result["pricing_complete"] is False
    assert result["pricing_verified"] is False


def test_partial_component_does_not_claim_catalog_verification(monkeypatch):
    monkeypatch.setattr(
        app, "archive_report", lambda report, key=None: key or "report.md"
    )
    monkeypatch.setattr(app, "send_report", lambda *args: "message-id")
    finding = build_resource("EBS", "vol-1", region="us-east-1", size_gb=100)
    priced = {
        **finding,
        "monthly_cost": 8.0,
        "pricing": {
            "source": "live-catalog",
            "complete": False,
            "components": [{"name": "storage"}],
            "rate_evidence": [{"sku": "sku", "observed_at": "2026-11-15"}],
        },
    }
    monkeypatch.setattr(app, "estimate_monthly_waste", lambda rows: ([priced], 8.0))
    result = app.finalize(
        _complete_scans([finding]),
        Config.load(),
        "123456789012",
        "partial-price",
        durable=False,
    )
    assert result["pricing_status"] == "incomplete"
    assert result["pricing_complete"] is False
    assert result["pricing_verified"] is False


def test_pricing_failure_counts_unpriced_findings(monkeypatch):
    monkeypatch.setattr(
        app, "archive_report", lambda report, key=None: key or "report.md"
    )
    monkeypatch.setattr(app, "send_report", lambda *args: "message-id")
    monkeypatch.setattr(
        app,
        "estimate_monthly_waste",
        lambda rows: (_ for _ in ()).throw(RuntimeError("pricing unavailable")),
    )
    finding = build_resource("EBS", "vol-1", region="us-east-1", size_gb=100)
    result = app.finalize(
        _complete_scans([finding]),
        Config.load(),
        "123456789012",
        "pricing-failure",
        durable=False,
    )
    assert result["pricing_status"] == "incomplete"
    assert result["unpriced_resources"] == 1
    assert result["pricing_verified"] is False


def test_estimator_dropping_a_finding_is_incomplete(monkeypatch):
    monkeypatch.setattr(
        app, "archive_report", lambda report, key=None: key or "report.md"
    )
    monkeypatch.setattr(app, "send_report", lambda *args: "message-id")
    monkeypatch.setattr(app, "estimate_monthly_waste", lambda rows: ([], 0.0))
    finding = build_resource("EBS", "vol-1", region="us-east-1", size_gb=100)
    result = app.finalize(
        _complete_scans([finding]),
        Config.load(),
        "123456789012",
        "dropped",
        durable=False,
    )
    assert result["unpriced_resources"] == 1
    assert result["pricing_status"] == "incomplete"
    assert result["pricing_verified"] is False


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.metadata = {}

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {
            "ContentLength": len(self.objects[Key]),
            "Metadata": self.metadata.get(Key, {}),
        }

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, Metadata, **kwargs):
        if Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body
        self.metadata[Key] = Metadata
        return {}


def test_prepared_artifact_never_exceeds_replay_read_limit(monkeypatch):
    monkeypatch.setenv("REPORT_BUCKET", "audit-bucket")
    s3 = MemoryS3()
    monkeypatch.setattr(s3_archiver, "get_client", lambda service: s3)
    monkeypatch.setattr(app, "send_report", lambda *args: "message-id")
    config = replace(Config.load(), max_finalizer_total_bytes=1024)
    finding = build_resource("EIP", "eipalloc-1", reason="x" * 10000)
    result = app.finalize(
        _complete_scans([finding]), config, "123456789012", "size-limit"
    )
    base = "reports/123456789012/us-east-1/size-limit"
    assert result["status"] == "partial"
    assert base + "/findings.json" not in s3.objects
    assert base + "/manifest.json" in s3.objects


# SNS delivery moved to the Deliver step (see test_workflow_steps.py).
@pytest.mark.parametrize("failure_point", ["ack"])
def test_finalizer_replays_immutable_analysis_after_late_failure(
    monkeypatch, failure_point
):
    from utils.run_store import RetryableStageError

    monkeypatch.setenv("REPORT_BUCKET", "audit-bucket")
    monkeypatch.setenv("PRICING_MODE", "static")
    s3 = MemoryS3()
    monkeypatch.setattr(finalize_run, "get_client", lambda service: s3)
    monkeypatch.setattr(s3_archiver, "get_client", lambda service: s3)
    publish_calls = []

    def publish(message, result):
        publish_calls.append(result["run_id"])
        if failure_point == "sns" and len(publish_calls) == 1:
            raise ClientError({"Error": {"Code": "SlowDown"}}, "Publish")
        return "message-id"

    monkeypatch.setattr(app, "send_report", publish)

    class Store:
        attempts = 0
        releases = 0

        def acquire(self, run, stage):
            self.attempts += 1
            return f"lease-{self.attempts}", None

        def finish(self, run, stage, token, result):
            if failure_point == "ack" and self.attempts == 1:
                raise ClientError({"Error": {"Code": "SlowDown"}}, "UpdateItem")

        def release(self, run, stage, token):
            self.releases += 1

    store = Store()
    monkeypatch.setattr(finalize_run, "RunStore", lambda: store)
    finding = build_resource("EIP", "eipalloc-1", region="us-east-1")
    artifact = json.dumps(
        {
            "scanner": "scan_unattached_eips",
            "status": "complete",
            "discovery_complete": True,
            "findings": [finding],
            "inventory": [finding],
            "errors": [],
        }
    ).encode()
    base = "reports/123456789012/us-east-1/replay"
    scanner_key = base + "/attempts/scan_unattached_eips/lease.json"
    s3.objects[scanner_key] = artifact
    event = {
        "run_id": "replay",
        "account_id": "123456789012",
        "config": asdict(Config.load()),
        "outputs": [
            {
                "scanner": "scan_unattached_eips",
                "bucket": "audit-bucket",
                "key": scanner_key,
            }
        ],
    }
    context = type(
        "Context", (), {"get_remaining_time_in_millis": lambda self: 240000}
    )()

    with pytest.raises(RetryableStageError):
        finalize_run.handler(event, context)
    first_findings = s3.objects[base + "/findings.json"]
    result = finalize_run.handler(event, context)
    assert s3.objects[base + "/findings.json"] == first_findings
    assert result["archive_uri"] == "s3://audit-bucket/" + base + "/report.md"
    assert result["delivery"] == {
        "archive": True,
        "notification": False,
        "notification_deferred": True,
    }
    assert json.loads(s3.objects[base + "/manifest.json"])["result"] == result
    assert store.releases == 1
    assert publish_calls == []


@pytest.mark.parametrize("artifact", [None, b"{invalid-json"])
def test_permanent_artifact_read_failure_preserves_other_scanners(
    monkeypatch, artifact
):
    monkeypatch.setenv("REPORT_BUCKET", "audit-bucket")
    s3 = MemoryS3()
    monkeypatch.setattr(finalize_run, "get_client", lambda service: s3)
    monkeypatch.setattr(
        finalize_run,
        "RunStore",
        lambda: type(
            "Store",
            (),
            {
                "acquire": lambda self, *args: ("lease", None),
                "finish": lambda self, *args: None,
                "release": lambda self, *args: None,
            },
        )(),
    )
    captured = []
    monkeypatch.setattr(
        finalize_run,
        "finalize",
        lambda results, *args, **kwargs: (
            captured.extend(results) or {"status": "partial"}
        ),
    )
    base = "reports/123456789012/us-east-1/missing"
    key = base + "/attempts/scan_unattached_eips/lease.json"
    if artifact is not None:
        s3.objects[key] = artifact
    event = {
        "run_id": "missing",
        "account_id": "123456789012",
        "config": asdict(Config.load()),
        "outputs": [
            {"scanner": "scan_unattached_eips", "bucket": "audit-bucket", "key": key}
        ],
    }
    context = type(
        "Context", (), {"get_remaining_time_in_millis": lambda self: 240000}
    )()
    result = finalize_run.handler(event, context)
    assert result["status"] == "partial"
    assert captured[0]["status"] == "failed"
    assert captured[0]["errors"][0]["type"] == (
        "ClientError" if artifact is None else "JSONDecodeError"
    )


def test_timeout_retry_waits_past_lease_and_is_bounded():
    workflow = json.loads(Path("infra/workflow.asl.json").read_text())
    tasks = [
        workflow["States"]["Scan"]["ItemProcessor"]["States"]["InvokeScanner"],
        workflow["States"]["Finalize"],
    ]
    for task in tasks:
        rule = next(r for r in task["Retry"] if "Sandbox.Timedout" in r["ErrorEquals"])
        assert {"Sandbox.Timedout", "Lambda.Unknown", "States.Timeout"} <= set(
            rule["ErrorEquals"]
        )
        assert rule["IntervalSeconds"] > 330
        assert rule["MaxAttempts"] == 1
    assert workflow["TimeoutSeconds"] >= 3000


def test_replay_read_distinguishes_absent_from_denied():
    class DeniedS3:
        def head_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")

    with pytest.raises(ClientError):
        finalize_run._load_existing(
            DeniedS3(), "bucket", "reports/run/manifest.json", 1024
        )


def test_runtime_roles_can_only_write_their_artifact_kind():
    import yaml

    template = yaml.safe_load(Path("infra/template.yaml").read_text())
    roles = template["Resources"]
    scanner_statements = roles["ScannerRole"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"]
    finalizer_statements = roles["FinalizerRole"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"]
    scanner_put = next(
        s for s in scanner_statements if "s3:PutObject" in s.get("Action", [])
    )
    finalizer_put = next(
        s for s in finalizer_statements if "s3:PutObject" in s.get("Action", [])
    )
    assert scanner_put["Resource"]["Fn::Sub"].endswith("/attempts/*")
    assert finalizer_put["Resource"]["Fn::Sub"] == "${ReportBucket.Arn}/reports/*"
    assert any("s3:ListBucket" in s.get("Action", []) for s in finalizer_statements)
