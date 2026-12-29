"""Post-deploy smoke test: start one cheap run through the real Starter and check its output.

Usage: python scripts/smoke_test.py --stack waste-hunter-staging
"""

import argparse
import json
import os
import sys
import time
import uuid

import boto3

DEFAULT_SCANNERS = "scan_unattached_eips,scan_unattached_ebs"


def outputs(cfn, stack):
    described = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in described.get("Outputs", [])}


def summarize_failure(states, execution_arn, out=None):
    """Failed/aborted history events as markdown, newest first, for the job summary."""
    events = states.get_execution_history(
        executionArn=execution_arn, reverseOrder=True, maxResults=100
    )["events"]
    lines = [f"### Smoke test failed: `{execution_arn}`", "", "| id | type | detail |", "|---|---|---|"]
    for event in events:
        detail = next(
            (v for k, v in event.items() if k.endswith("EventDetails") and isinstance(v, dict)),
            {},
        )
        if "Failed" in event["type"] or "TimedOut" in event["type"] or "Aborted" in event["type"]:
            text = f"{detail.get('error', '')}: {detail.get('cause', '')}"[:500].replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {event['id']} | {event['type']} | {text} |")
    report = "\n".join(lines) + "\n"
    path = out or os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(report)
    print(report, file=sys.stderr)
    return report


def degraded(result, scanners):
    """Everything short of a fully clean run; "partial" must not pass a deployment gate."""
    delivery = result.get("delivery") or {}
    checks = {
        f"status is {result.get('status')}": result.get("status") == "ok",
        "report was not archived": delivery.get("archive") is True,
        "notification was not sent": delivery.get("notification") is True,
        "discovery is incomplete": result.get("discovery_complete") is True,
        f"scanner outcomes are {result.get('scanner_outcomes')}": result.get("scanner_outcomes")
        == dict.fromkeys(scanners, "complete"),
    }
    return [problem for problem, ok in checks.items() if not ok]


def run(session, stack, scanners, timeout, sleep=time.sleep, clock=time.monotonic):
    stack_outputs = outputs(session.client("cloudformation"), stack)
    key = "smoke-{}-{}-{}".format(
        os.getenv("GITHUB_RUN_ID", uuid.uuid4().hex), os.getenv("GITHUB_RUN_ATTEMPT", "1"), stack
    )
    response = session.client("lambda").invoke(
        FunctionName=stack_outputs["StarterFunction"],
        Payload=json.dumps({"idempotency_key": key, "scanners": scanners}).encode(),
    )
    with response["Payload"] as body:
        started = json.loads(body.read())
    if response.get("FunctionError") or started.get("status") not in {"accepted", "completed"}:
        raise RuntimeError(f"Starter rejected the smoke run: {started}")
    states = session.client("stepfunctions")
    arn, deadline = started["execution_arn"], clock() + timeout
    while True:
        execution = states.describe_execution(executionArn=arn)
        if execution["status"] not in {"RUNNING", "PENDING"} or clock() > deadline:
            break
        sleep(10)
    if execution["status"] != "SUCCEEDED":
        summarize_failure(states, arn)
        raise RuntimeError(f"Execution ended {execution['status']}")
    result = json.loads(execution["output"])
    bucket = stack_outputs["ReportBucket"]
    base = f"reports/{result['account_id']}/{result['region']}/{result['run_id']}"
    s3 = session.client("s3")
    s3.head_object(Bucket=bucket, Key=base + "/report.md")
    # delivery.json, not manifest.json: the manifest is written before the email is sent.
    with s3.get_object(Bucket=bucket, Key=base + "/delivery.json")["Body"] as body:
        recorded = json.load(body)["result"]
    failures = degraded(result, scanners)
    if recorded != result:
        failures.append("delivery.json differs from the execution output")
    if failures:
        raise RuntimeError(f"Run {result['run_id']} is degraded: " + "; ".join(failures))
    print(f"Smoke test passed: run {result['run_id']} status {result['status']}, "
          f"summary {result.get('summary_source')}, notification {result['delivery'].get('notification')}")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--stack", required=True)
    parser.add_argument("--region", default=os.getenv("AWS_REGION"))
    parser.add_argument("--scanners", default=DEFAULT_SCANNERS)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args(argv)
    try:
        run(boto3.Session(region_name=args.region), args.stack, args.scanners.split(","), args.timeout)
    except Exception as exc:
        print(f"Smoke test failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
