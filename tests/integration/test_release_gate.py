"""Opt-in sandbox release gate. Invokes reports and aborts one test execution."""

import json
import os
import time
import uuid

import boto3
import pytest

pytestmark = [
    pytest.mark.staging,
    pytest.mark.skipif(
        os.getenv("AWS_RELEASE_GATE_ENABLED") != "true",
        reason="Release gate requires an explicitly approved sandbox account",
    ),
]


def _invoke(session, function, event):
    response = session.client("lambda").invoke(
        FunctionName=function, Payload=json.dumps(event).encode()
    )
    assert "FunctionError" not in response, response
    with response["Payload"] as body:
        result = json.loads(body.read())
    assert result["execution_arn"] and result["run_id"]
    return result


def _wait(session, arn):
    states = session.client("stepfunctions")
    deadline = time.monotonic() + 1300
    while time.monotonic() < deadline:
        execution = states.describe_execution(executionArn=arn)
        if execution["status"] not in {"RUNNING", "PENDING", "STOPPING"}:
            return execution
        time.sleep(10)
    pytest.fail(f"Execution did not finish: {arn}")


def _ids(client, operation, key, id_key, **kwargs):
    return {
        item[id_key]
        for page in client.get_paginator(operation).paginate(**kwargs)
        for item in page.get(key, [])
        if item.get(id_key)
    }


def _independent_inventory(session, scanners):
    """Compare every supported inventory path with fresh, direct AWS API reads."""
    ec2 = session.client("ec2")
    expected = {
        "EC2": {
            item["InstanceId"]
            for page in ec2.get_paginator("describe_instances").paginate()
            for reservation in page.get("Reservations", [])
            for item in reservation.get("Instances", [])
            if item.get("InstanceId")
        },
        "EBS": _ids(ec2, "describe_volumes", "Volumes", "VolumeId"),
        "EIP": {
            item.get("AllocationId") or f"public-ip/{item['PublicIp']}"
            for item in ec2.describe_addresses().get("Addresses", [])
            if item.get("AllocationId") or item.get("PublicIp")
        },
        "SNAPSHOT": _ids(
            ec2, "describe_snapshots", "Snapshots", "SnapshotId", OwnerIds=["self"]
        ),
    }
    rds = session.client("rds")
    expected["RDS_INSTANCE"] = _ids(
        rds, "describe_db_instances", "DBInstances", "DBInstanceIdentifier"
    )
    expected["RDS_CLUSTER"] = _ids(
        rds, "describe_db_clusters", "DBClusters", "DBClusterIdentifier"
    )
    expected["ELB"] = _ids(
        session.client("elbv2"),
        "describe_load_balancers",
        "LoadBalancers",
        "LoadBalancerName",
    ) | _ids(
        session.client("elb"),
        "describe_load_balancers",
        "LoadBalancerDescriptions",
        "LoadBalancerName",
    )
    actual = {kind: set() for kind in expected}
    for scan in scanners:
        for resource in scan.get("inventory", []):
            if resource.get("type") in actual:
                actual[resource["type"]].add(resource["id"])
    assert actual == expected, {
        kind: {
            "missing": sorted(expected[kind] - actual[kind]),
            "extra": sorted(actual[kind] - expected[kind]),
        }
        for kind in expected
        if actual[kind] != expected[kind]
    }


def _verify_full_run(session, execution, require_findings=False):
    assert execution["status"] == "SUCCEEDED", execution
    result = json.loads(execution["output"])
    assert result["status"] == "ok", result
    assert result["discovery_complete"] is True, result
    if result["resources"]:
        assert result["pricing_complete"] is True, result
        assert result["pricing_verified"] is True, result
    else:
        assert result["pricing_status"] == "not_applicable", result
        assert result["pricing_complete"] is False, result
        assert result["pricing_verified"] is False, result
    if require_findings:
        assert result["resources"] > 0 and result["priced_resources"] > 0
    assert result["delivery"] == {"archive": True, "notification": True}
    bucket, key = result["archive_uri"].removeprefix("s3://").split("/", 1)
    base = key.rsplit("/", 1)[0]
    s3 = session.client("s3")
    with s3.get_object(Bucket=bucket, Key=base + "/manifest.json")["Body"] as body:
        manifest = json.load(body)
    with s3.get_object(Bucket=bucket, Key=base + "/delivery.json")["Body"] as body:
        assert json.load(body)["result"] == result
    with s3.get_object(Bucket=bucket, Key=base + "/findings.json")["Body"] as body:
        findings = json.load(body)
    with s3.get_object(Bucket=bucket, Key=base + "/report.md")["Body"] as body:
        report = body.read().decode()
    assert manifest["result"]["run_id"] == result["run_id"]
    assert manifest["result"]["status"] == "ok"
    assert len(findings["scanners"]) == 7
    assert len(findings["findings"]) == result["resources"]
    assert result["run_id"] in report
    _independent_inventory(session, findings["scanners"])
    return result


def _verify_region_catalog_rate(region):
    """Qualify one supported regional rate even when discovery finds no waste."""
    from cost_engine.estimator import (
        PRICE_EVIDENCE,
        PRICE_SOURCE,
        clear_price_cache,
        get_price,
    )

    clear_price_cache()
    rate = get_price("EBS", region, "live", volume_type="gp3")
    evidence = PRICE_EVIDENCE.get() or {}
    assert rate is not None and rate >= 0, region
    assert PRICE_SOURCE.get() == "live-catalog", region
    assert evidence.get("sku") and evidence.get("observed_at"), evidence


def test_three_consecutive_complete_scans_including_recovery():
    account_id = os.environ["STAGING_ACCOUNT_ID"]
    stack = os.environ["STAGING_STACK_NAME"]
    regions = [r.strip() for r in os.environ["STAGING_REGIONS"].split(",") if r.strip()]
    assert "staging" in stack.lower() and len(regions) >= 2
    assert len(regions) == len(set(regions))
    function = f"{stack}-StarterFunction"
    primary = boto3.Session(region_name=regions[0])
    assert primary.client("sts").get_caller_identity()["Account"] == account_id
    _verify_region_catalog_rate(regions[0])

    identity = "release-recovery-" + uuid.uuid4().hex
    interrupted = _invoke(primary, function, {"idempotency_key": identity})
    primary.client("stepfunctions").stop_execution(
        executionArn=interrupted["execution_arn"],
        error="SandboxQualificationInterruption",
        cause="Intentional release-gate recovery exercise",
    )
    assert _wait(primary, interrupted["execution_arn"])["status"] == "ABORTED"
    assert (
        _invoke(primary, function, {"idempotency_key": identity})["redrive_required"]
        is True
    )
    recovered = _invoke(
        primary,
        function,
        {"idempotency_key": identity, "redrive_key": uuid.uuid4().hex},
    )
    _verify_full_run(primary, _wait(primary, recovered["execution_arn"]), True)

    for _ in range(2):
        event = {"idempotency_key": "release-full-" + uuid.uuid4().hex}
        started = _invoke(primary, function, event)
        assert (
            _invoke(primary, function, event)["execution_arn"]
            == started["execution_arn"]
        )
        _verify_full_run(primary, _wait(primary, started["execution_arn"]), True)

    for region in regions[1:]:
        session = boto3.Session(region_name=region)
        assert session.client("sts").get_caller_identity()["Account"] == account_id
        _verify_region_catalog_rate(region)
        started = _invoke(
            session, function, {"idempotency_key": "release-region-" + uuid.uuid4().hex}
        )
        _verify_full_run(session, _wait(session, started["execution_arn"]))
