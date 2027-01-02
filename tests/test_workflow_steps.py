"""Attribute, Summarize, Deliver, pre-traffic hook, and the workflow/template contract."""

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from orchestration import attribute, deliver, pre_traffic_hook, run_artifacts, summarize
from orchestration.start_run import requested_scanners
from reporting.action_plan import prioritize
from utils.logging_config import LOG_CONTEXT, JsonFormatter, bind_log_context

FIXTURES = Path(__file__).parent / "fixtures"
RESULT = {"run_id": "run1", "account_id": "123456789012", "region": "ap-south-1", "status": "ok"}
BASE = "reports/123456789012/ap-south-1/run1"


def rows(name):
    return prioritize(json.loads((FIXTURES / f"findings_{name}.json").read_text())["findings"])


class FakeS3:
    def __init__(self, objects=None):
        self.objects = {k: json.dumps(v).encode() for k, v in (objects or {}).items()}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("REPORT_BUCKET", "reports-bucket")
    monkeypatch.setenv("RUN_TABLE", "runs")


# ---------- run artifacts ----------

def test_run_base_rejects_path_injection():
    assert run_artifacts.run_base(RESULT) == BASE
    with pytest.raises(ValueError):
        run_artifacts.run_base({**RESULT, "run_id": "../other"})


def test_ranked_findings_follow_priority_and_fall_back_to_cost():
    small = rows("small")
    old = [{k: v for k, v in r.items() if k != "priority"} for r in small]
    for stored, expected in ((small, small), (old, sorted(old, key=lambda r: -(r["monthly_cost"] or 0)))):
        s3 = FakeS3({BASE + "/findings.json": {"findings": stored[::-1]}})
        ranked = run_artifacts.ranked_findings(s3, RESULT)
        assert [r["id"] for r in ranked] == [r["id"] for r in expected]


def test_attribution_key_must_belong_to_the_run():
    with pytest.raises(ValueError):
        run_artifacts.load_attribution(FakeS3(), {**RESULT, "attribution": {"value": {"key": "reports/x/attribution.json"}}})
    assert run_artifacts.load_attribution(FakeS3(), RESULT) == {}


# ---------- Summarize ----------

def tool_response(payload, tokens=(120, 40)):
    return {
        "output": {"message": {"role": "assistant", "content": [
            {"toolUse": {"toolUseId": "t1", "name": "submit_summary", "input": payload}}]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1], "totalTokens": sum(tokens)},
        "metrics": {"latencyMs": 10},
    }


def run_generate(payload, findings="small", attribution=None):
    client = boto3.client("bedrock-runtime", region_name="ap-south-1")
    with Stubber(client) as stub:
        stub.add_response("converse", tool_response(payload))
        return summarize.generate(rows(findings), attribution or {}, client, "global.anthropic.claude-haiku-5-5")


GOOD = {
    "headline": "Three idle resources need a decision.",
    "top_actions": [
        {"resource_id": "vol-0a1b2c3d4e5f60001", "rationale": "Unattached for 45 days; created by principal-1."},
        {"resource_id": "eipalloc-0a1b2c3d4e5f6", "rationale": "Low monthly cost and cannot be undone."},
        {"resource_id": "snap-0a1b2c3d4e5f60002", "rationale": "Cost unknown."},
    ],
    "risks": ["Snapshot the volume before deleting it."],
}


def act(rationale):
    return {**GOOD, "top_actions": [{**GOOD["top_actions"][0], "rationale": rationale}, *GOOD["top_actions"][1:]]}


def test_valid_response_is_accepted_and_numbers_come_from_the_report():
    rows_small = rows("small")
    attribution = {next(r["resource_key"] for r in rows_small if r["type"] == "EBS"): {"created_by": "arn:aws:iam::123456789012:user/alice", "source_ip_type": "console"}}
    summary, usage = run_generate(GOOD, attribution=attribution)
    assert [a["resource_id"] for a in summary["top_actions"]] == [r["id"] for r in rows_small]
    action = next(a for a in summary["top_actions"] if a["type"] == "EBS")
    assert action["monthly_cost"] == 8.0 and action["type"] == "EBS"
    # Pseudonym in, real principal back out.
    assert "user/alice" in action["rationale"] and "principal-1" not in action["rationale"]
    assert usage["input_tokens"] == 120


def test_creator_claim_without_attribution_is_rejected():
    with pytest.raises(summarize.SummaryValidationError, match="ungrounded principal"):
        run_generate(GOOD)


def test_grounded_numbers_and_ids_in_prose_are_accepted():
    summary, _ = run_generate(act("vol-0a1b2c3d4e5f60001 is a 100 GiB gp3 volume, unattached for 45 days."))
    assert len(summary["top_actions"]) == 3


def test_prompt_never_contains_real_principals_or_tag_values():
    rows_small = rows("small")
    attribution = {next(r["resource_key"] for r in rows_small if r["type"] == "EBS"): {"created_by": "arn:aws:iam::123456789012:user/alice"}}
    prompt, principals = summarize._prompt_rows(rows_small, attribution)
    text = json.dumps(prompt)
    assert "alice" not in text and "team-a" not in text
    assert principals == {"principal-1": "arn:aws:iam::123456789012:user/alice"}


@pytest.mark.parametrize(
    "payload, message",
    [
        ({**GOOD, "top_actions": [{"resource_id": "vol-doesnotexist", "rationale": "x"}]}, "hallucinated"),
        ({**GOOD, "headline": "Save $120 a month."}, "money"),
        ({"headline": "x"}, "top_actions"),
        ({**GOOD, "top_actions": "not a list"}, "top_actions"),
        ({**GOOD, "top_actions": [GOOD["top_actions"][0]] * 2}, "duplicate"),
        ({**GOOD, "top_actions": GOOD["top_actions"][1:]}, "left out"),
        ({**GOOD, "note": "extra"}, "only the schema"),
        ({**GOOD, "top_actions": [{**GOOD["top_actions"][0], "cost": 5}]}, "only the schema"),
        ({**GOOD, "headline": "This volume is 35% of monthly waste."}, "proportion"),
        ({**GOOD, "headline": "Volumes are half of the bill."}, "proportion"),
        ({**GOOD, "risks": ["Affects 400 users."]}, "ungrounded number"),
        ({**GOOD, "headline": "Eight resources are idle."}, "ungrounded number"),
        (act("Idle for 200 days."), "ungrounded number"),  # 200 is another finding's age
        (act("Created by principal-2."), "ungrounded principal"),
        (act("Created by Bob."), "ungrounded creator"),
        (act("Bob created this volume."), "ungrounded creator"),
        (act("Ask bob@example.com."), "ungrounded principal"),
        (act("Idle because its instance was terminated."), "ungrounded cause"),
    ],
)
def test_invalid_output_raises_validation_error(payload, message):
    key = next(r["resource_key"] for r in rows("small") if r["type"] == "EBS")
    with pytest.raises(summarize.SummaryValidationError, match=message):
        run_generate(payload, attribution={key: {"created_by": "arn:aws:iam::1:user/a"}})


def test_excluded_resource_never_reaches_the_summary():
    allowed = {"resource_id": "eipalloc-0e0e0e0e0e0e0", "rationale": "Low monthly cost."}
    excluded = {"resource_id": "vol-0e0e0e0e0e0e0e001", "rationale": "Delete this volume."}
    payload = {"headline": "One finding.", "top_actions": [allowed], "risks": []}
    assert len(run_generate(payload, findings="excluded")[0]["top_actions"]) == 1
    with pytest.raises(summarize.SummaryValidationError, match="hallucinated"):
        run_generate({**payload, "top_actions": [allowed, excluded]}, findings="excluded")


def test_model_order_is_ignored_and_only_the_top_five_are_explained():
    top = rows("large")[:5]
    payload = {"headline": "Five findings need a decision.", "risks": [],
               "top_actions": [{"resource_id": r["id"], "rationale": "Ranked by its factors."} for r in top[::-1]]}
    summary, _ = run_generate(payload, findings="large")
    assert [a["resource_id"] for a in summary["top_actions"]] == [r["id"] for r in top]


def test_no_tool_call_is_rejected():
    client = boto3.client("bedrock-runtime", region_name="ap-south-1")
    response = tool_response(GOOD)
    response["output"]["message"]["content"] = [{"text": "{not json"}]
    with Stubber(client) as stub:
        stub.add_response("converse", response)
        with pytest.raises(summarize.SummaryValidationError, match="exactly once"):
            summarize.generate(rows("small"), {}, client, "global.anthropic.claude-haiku-5-5")


def test_throttling_propagates_for_the_workflow_retry_and_catch():
    client = boto3.client("bedrock-runtime", region_name="ap-south-1")
    with Stubber(client) as stub:
        stub.add_client_error("converse", service_error_code="ThrottlingException")
        with pytest.raises(ClientError) as raised:
            summarize.generate(rows("small"), {}, client, "m")
    # Lambda reports the class name as errorType; the ASL Retry matches on it.
    assert type(raised.value).__name__ == "ThrottlingException"


def test_empty_findings_make_no_bedrock_call(monkeypatch):
    monkeypatch.setattr(summarize, "get_client", Mock(side_effect=AssertionError("no AWS call")))
    out = summarize.handler({**RESULT, "resources": 0}, None)
    assert out["source"] == "deterministic" and out["top_actions"] == []
    out = summarize.handler({**RESULT, "resources": 0, "suppressed_resources": 2}, None)
    assert "all 2 findings are suppressed" in out["headline"]


def test_deterministic_mode_never_creates_a_bedrock_client(monkeypatch):
    s3 = FakeS3({BASE + "/findings.json": {"findings": rows("small")}})

    def client(service, config=None):
        assert service == "s3"
        return s3
    monkeypatch.setattr(summarize, "get_client", client)
    monkeypatch.setenv("SUMMARY_MODE", "deterministic")
    out = summarize.handler({**RESULT, "resources": 3}, None)
    assert out["source"] == "deterministic" and out["headline"].startswith(f"{len(rows('small'))} to review")
    monkeypatch.setenv("SUMMARY_MODE", "off")
    with pytest.raises(ValueError, match="SUMMARY_MODE"):
        summarize.handler({**RESULT, "resources": 3}, None)


def test_handler_emits_token_metrics(monkeypatch, capsys):
    monkeypatch.setenv("BEDROCK_MODEL_ID", "global.anthropic.claude-haiku-5-5")
    client = boto3.client("bedrock-runtime", region_name="ap-south-1")
    s3 = FakeS3({BASE + "/findings.json": {"findings": rows("small")}})
    monkeypatch.setattr(summarize, "get_client", lambda service, config=None: s3 if service == "s3" else client)
    with Stubber(client) as stub:
        stub.add_response("converse", tool_response(act("Unattached for 45 days.")))
        out = summarize.handler({**RESULT, "resources": 3}, None)
    assert out["source"] == "llm"
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert emf[-1]["SummaryOutputTokens"] == 40 and "run_id" not in emf[-1]["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]


# ---------- Attribute ----------

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def event(name, rid, arn="arn:aws:iam::123456789012:user/alice", agent="aws-cli/2.15"):
    return {
        "EventName": name,
        "EventTime": NOW - timedelta(days=5),
        "CloudTrailEvent": json.dumps({"userIdentity": {"type": "IAMUser", "arn": arn}, "userAgent": agent,
                                       "sourceIPAddress": "203.0.113.5"}),
        "Resources": [{"ResourceName": rid}],
    }


def lookup_one(row, responses):
    client = boto3.client("cloudtrail", region_name="ap-south-1")
    pacer = attribute._Pacer(sleep=lambda s: None)
    with Stubber(client) as stub:
        for r in responses:
            if r == "throttle":
                stub.add_client_error("lookup_events", service_error_code="ThrottlingException")
            else:
                stub.add_response("lookup_events", r)
        return attribute.lookup(client, row, pacer, NOW)


@pytest.mark.parametrize("typ, name", [
    ("EBS", "CreateVolume"), ("EC2", "RunInstances"), ("EIP", "AllocateAddress"),
    ("SNAPSHOT", "CreateSnapshot"), ("RDS_INSTANCE", "CreateDBInstance"), ("ELB", "CreateLoadBalancer"),
])
def test_creating_event_is_found_for_each_type(typ, name):
    out = lookup_one({"id": "r-1", "type": typ}, [{"Events": [event("AttachVolume", "r-1"), event(name, "r-1")]}])
    assert out["attribution"] == "found"
    assert out["created_by"].endswith("user/alice") and out["source_ip_type"] == "cli/sdk"


def test_disk_made_by_a_server_launch_is_found_under_the_server():
    created = NOW - timedelta(days=5)
    row = {"id": "vol-1", "type": "EBS", "age_days": 5,
           "details": {"instance_id": "i-1", "created_at": created.isoformat()}}
    client = Mock()
    client.lookup_events.side_effect = [{"Events": []}, {"Events": [event("StopInstances", "i-1"), event("RunInstances", "i-1")]}]
    out = attribute.lookup(client, row, attribute._Pacer(sleep=lambda s: None), NOW)
    assert out["attribution"] == "found" and out["event_name"] == "RunInstances"
    params = client.lookup_events.call_args.kwargs
    assert params["LookupAttributes"][0]["AttributeValue"] == "i-1"
    # Only launches around the disk's creation count, so a disk attached later gets no creator.
    assert params["StartTime"] == created - attribute.LAUNCH_WINDOW
    assert params["EndTime"] == created + attribute.LAUNCH_WINDOW
    assert lookup_one(row, [{"Events": []}, {"Events": []}])["attribution"].startswith("not found")


@pytest.mark.parametrize("row, responses", [
    ({"id": "v", "type": "EBS", "age_days": 200}, [{"Events": []}]),
    ({"id": "v", "type": "EBS"}, ["throttle"] * 3),
])
def test_server_fallback_is_skipped_when_it_cannot_help(row, responses):
    row["details"] = {"instance_id": "i-1", "created_at": "2026-05-15T00:00:00+00:00"}
    assert lookup_one(row, responses)["attribution"].startswith("unavailable")


def test_console_and_service_sources():
    console = lookup_one({"id": "v", "type": "EBS"}, [{"Events": [event("CreateVolume", "v", agent="console.amazonaws.com")]}])
    assert console["source_ip_type"] == "console"
    detail = {"userIdentity": {"type": "AWSService", "invokedBy": "autoscaling.amazonaws.com"}}
    assert attribute._source_type(detail) == "service"


def test_paging_follows_next_token():
    out = lookup_one({"id": "v", "type": "EBS"}, [{"Events": [], "NextToken": "t"}, {"Events": [event("CreateVolume", "v")]}])
    assert out["attribution"] == "found"


def test_throttling_retries_then_gives_up_honestly():
    ok = lookup_one({"id": "v", "type": "EBS"}, ["throttle", {"Events": [event("CreateVolume", "v")]}])
    assert ok["attribution"] == "found"
    gave_up = lookup_one({"id": "v", "type": "EBS"}, ["throttle", "throttle", "throttle"])
    assert gave_up == {"attribution": "unavailable (throttled or service error)", "history_exhausted": False}


def test_page_limit_is_not_reported_as_not_found():
    out = lookup_one({"id": "v", "type": "EBS", "age_days": 200}, [{"Events": [], "NextToken": "t"}] * attribute.MAX_PAGES)
    assert out == {"attribution": "incomplete (page limit reached)", "history_exhausted": False}
    done = lookup_one({"id": "v", "type": "EBS"}, [{"Events": []}])
    assert done == {"attribution": "not found in 90-day history", "history_exhausted": True}


@pytest.mark.parametrize("throttled", [False, True])
def test_deadline_stops_a_lookup_between_requests(throttled):
    now = [0.0]
    pacer = attribute._Pacer(sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0], deadline=0.9)
    client = Mock()
    client.lookup_events.return_value = {"Events": [], "NextToken": "t"}
    if throttled:
        client.lookup_events.side_effect = ClientError({"Error": {"Code": "ThrottlingException"}}, "LookupEvents")
    entries = attribute.attribute(rows("small"), client, cap=50, pacer=pacer, now=NOW)
    assert {e["attribution"] for e in entries} == {"incomplete (time budget)"}
    assert now[0] < 0.9 and client.lookup_events.call_count <= 2
    assert attribute._output("k", entries)["status"] == "partial"


def test_old_resources_are_labelled_beyond_history_not_guessed():
    out = lookup_one({"id": "v", "type": "EBS", "age_days": 200}, [{"Events": []}])
    assert out["attribution"] == "unavailable (beyond 90-day history)"
    assert lookup_one({"id": "v", "type": "EBS", "age_days": 3}, [{"Events": []}])["attribution"].startswith("not found")
    assert attribute.lookup(None, {"id": "x", "type": "RDS_CLUSTERX"}, None, NOW)["attribution"] == "unsupported resource type"


def test_cap_and_pacing():
    sleeps, now = [], [0.0]
    pacer = attribute._Pacer(sleep=sleeps.append, clock=lambda: now[0])
    client = Mock()
    client.lookup_events.return_value = {"Events": []}
    entries = attribute.attribute(rows("small"), client, cap=1, pacer=pacer, now=NOW)
    assert [e["attribution"] for e in entries][1:] == ["skipped (cap)", "skipped (cap)"]
    assert client.lookup_events.call_count == 1 and sleeps == []
    now[0] = 0.1
    pacer.wait()
    assert sleeps and sleeps[0] == pytest.approx(0.4)


def test_attribute_handler_writes_once_and_reuses(monkeypatch):
    s3 = FakeS3({BASE + "/findings.json": {"findings": rows("small")}})
    trail = Mock()
    trail.lookup_events.return_value = {"Events": []}
    monkeypatch.setattr(attribute, "get_client", lambda service, config=None: s3 if service == "s3" else trail)
    written = {}
    monkeypatch.setattr(attribute, "archive_json", lambda value, key: written.setdefault(key, value))
    monkeypatch.setattr(attribute.time, "sleep", lambda s: None)
    ctx = SimpleNamespace(get_remaining_time_in_millis=lambda: 100000)
    out = attribute.handler(dict(RESULT), ctx)
    assert out["key"] == BASE + "/attribution.json" and out["entries"] == 3
    s3.objects[out["key"]] = json.dumps(written[out["key"]]).encode()
    trail.lookup_events.reset_mock()
    assert attribute.handler(dict(RESULT), ctx)["entries"] == 3
    trail.lookup_events.assert_not_called()


# ---------- Deliver ----------

class Store:
    def __init__(self, previous=None):
        self.previous, self.finished, self.released = previous, None, False

    def acquire(self, run, stage):
        return ("lease", None) if self.previous is None else (None, self.previous)

    def finish(self, run, stage, token, result):
        self.finished = result

    def release(self, run, stage, token):
        self.released = True


def deliver_with(monkeypatch, ev, send=None, store=None, s3=None):
    store = store or Store()
    sent, written = [], {}
    monkeypatch.setattr(deliver, "RunStore", lambda: store)
    monkeypatch.setattr(deliver, "get_client", lambda service: s3 or FakeS3())
    monkeypatch.setattr(deliver, "send_report", send or (lambda text, result: sent.append(text)))
    monkeypatch.setattr(deliver, "archive_json", lambda value, key: written.setdefault(key, value))
    return deliver.handler(ev, None), sent, written, store


FINAL = {**RESULT, "archive_uri": "s3://reports-bucket/" + BASE + "/report.md", "monthly_waste": 11.6,
         "delivery": {"archive": True, "notification": False, "notification_deferred": True}, "delivery_errors": 0}


def test_llm_summary_email_uses_report_numbers(monkeypatch, capsys):
    summary = {"source": "llm", "headline": "h", "risks": ["r"], "top_actions": [
        {"resource_id": "vol-1", "type": "EBS", "monthly_cost": 8.0, "created_by": "arn:aws:iam::1:user/a", "rationale": "why"}]}
    result, sent, written, store = deliver_with(monkeypatch, {**FINAL, "summary": {"value": summary}})
    assert "vol-1 (EBS, $8.00/mo; created by arn:aws:iam::1:user/a): why" in sent[0]
    assert result["delivery"] == {"archive": True, "notification": True}
    assert result["summary_source"] == "llm" and "summary" not in result
    assert store.finished == result and BASE + "/delivery.json" in written
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert any(m.get("SummaryOutcome") == 1 and m["Result"] == "llm" for m in emf)


def test_missing_summary_falls_back_and_emits_fallback_metric(monkeypatch, capsys):
    ev = {**FINAL, "summary": {"value": {"source": "fallback"}}, "summary_error": {"Error": "x"}}
    result, sent, _, _ = deliver_with(monkeypatch, ev)
    assert "Summary (AI-written" not in sent[0] and result["summary_source"] == "fallback"
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    fallback = next(m for m in emf if "SummaryOutcome" in m)
    assert fallback["Result"] == "fallback" and fallback["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [["Deployment", "Result"]]


def test_attribution_is_listed_in_email(monkeypatch):
    attribution = {"run_id": "run1", "entries": [
        {"resource_key": "k1", "id": "vol-1", "type": "EBS", "monthly_cost": 8.0, "age_days": 45, "attribution": "found",
         "created_by": "arn:aws:iam::1:user/a", "source_ip_type": "console", "created_at": "2026-10-01"},
        {"resource_key": "k2", "id": "snap-1", "type": "SNAPSHOT", "monthly_cost": None, "attribution": "skipped (cap)"}]}
    s3 = FakeS3({BASE + "/attribution.json": attribution})
    ev = {**FINAL, "attribution": {"value": {"key": BASE + "/attribution.json"}}}
    _, sent, _, _ = deliver_with(monkeypatch, ev, s3=s3)
    assert "vol-1 (EBS, $8.00/mo, 45 days old): arn:aws:iam::1:user/a via console" in sent[0]
    assert "snap-1 (SNAPSHOT, unpriced, age unknown): skipped (cap)" in sent[0]


def test_permanent_sns_failure_marks_partial_and_counts_delivery_error(monkeypatch, capsys):
    def fail(text, result):
        raise ValueError("SNS_TOPIC_ARN is not set")
    result, _, written, _ = deliver_with(monkeypatch, dict(FINAL), send=fail)
    assert result["status"] == "partial" and result["delivery_errors"] == 1
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    run = next(m for m in emf if "RunsPartial" in m)
    assert (run["RunsCompleted"], run["RunsPartial"], run["DeliveryErrors"]) == (0, 1, 1)
    assert written[BASE + "/delivery.json"]["delivery_errors"][0]["stage"] == "send_report"


def test_transient_sns_failure_releases_lease_for_retry(monkeypatch):
    from utils.run_store import RetryableStageError

    def slow(text, result):
        raise ClientError({"Error": {"Code": "SlowDown"}}, "Publish")
    store = Store()
    with pytest.raises(RetryableStageError):
        deliver_with(monkeypatch, dict(FINAL), send=slow, store=store)
    assert store.released and store.finished is None


def test_replay_returns_previous_result_without_sending(monkeypatch):
    result, sent, _, _ = deliver_with(monkeypatch, dict(FINAL), store=Store(previous={"status": "ok"}))
    assert result == {"status": "ok"} and sent == []


# ---------- pre-traffic hook ----------

JSON_SPEC = json.dumps({"version": 0.0, "Resources": [{"ScannerFunction": {"Type": "AWS::Lambda::Function", "Properties": {
    "Name": "waste-hunter-prod-ScannerFunction", "Alias": "live", "CurrentVersion": "3", "TargetVersion": "4"}}}]})
YAML_SPEC = "version: 0.0\nResources:\n- FinalizerFunction:\n    Type: AWS::Lambda::Function\n    Properties:\n      Name: waste-hunter-prod-FinalizerFunction\n      Alias: live\n      CurrentVersion: '7'\n      TargetVersion: '8'\n"


@pytest.mark.parametrize("spec, expected", [
    (JSON_SPEC, ("waste-hunter-prod-ScannerFunction", "4")),
    (YAML_SPEC, ("waste-hunter-prod-FinalizerFunction", "8")),
])
def test_hook_reads_target_from_appspec(spec, expected):
    deployment = {"deploymentInfo": {"revision": {"revisionType": "AppSpecContent", "appSpecContent": {"content": spec}}}}
    assert pre_traffic_hook.target(deployment) == expected


def test_hook_fixtures(static_pricing):
    scan = pre_traffic_hook.fixture("x-ScannerFunction", "d-1", "123456789012")
    assert scan["scanner"] == "scan_unattached_eips" and scan["run_id"] == "hook-d-1"
    fin = pre_traffic_hook.fixture("x-FinalizerFunction", "d-1", "123456789012")
    assert all("key" not in o for o in fin["outputs"]) and fin["scanners"]
    with pytest.raises(ValueError):
        pre_traffic_hook.fixture("x-StarterFunction", "d-1", "1")


def test_hook_covers_every_workflow_function_and_deliver_sends_no_email(monkeypatch):
    import yaml

    resources = yaml.safe_load(Path("infra/template.yaml").read_text(encoding="utf-8"))["Resources"]
    subs = resources["Workflow"]["Properties"]["DefinitionSubstitutions"]
    for ref in (v["Ref"] for k, v in subs.items() if k != "Partition"):
        name, kind = ref.split(".")
        assert kind == "Alias"
        assert resources[name]["Properties"]["DeploymentPreference"]["Hooks"]["PreTraffic"] == {"Ref": "PreTrafficHookFunction"}
        pre_traffic_hook.fixture(f"s-{name}", "d-1", "123456789012")
    ev = pre_traffic_hook.fixture("s-DeliverFunction", "d-1", "123456789012")
    out, sent, _, _ = deliver_with(monkeypatch, ev)
    assert sent == [] and pre_traffic_hook.check("s-DeliverFunction", ev, payload(out)) == out


def test_hook_checks_attribute_and_tolerates_only_model_noise():
    pre_traffic_hook.check("s-AttributeFunction", {}, payload({"entries": 1, "key": "r/attribution.json"}))
    pre_traffic_hook.check("s-SummarizeFunction", {}, payload({"source": "llm", "headline": "h"}))
    pre_traffic_hook.check("s-SummarizeFunction", {}, payload({"errorType": "SummaryValidationError"}, "Unhandled"))
    for name, error in (("Summarize", "AccessDeniedException"), ("Attribute", "ThrottlingException")):
        with pytest.raises(pre_traffic_hook.HookCheckFailed, match=error):
            pre_traffic_hook.check(f"s-{name}Function", {}, payload({"errorType": error}, "Unhandled"))


def test_hook_holds_the_summary_to_its_configured_mode():
    def check(out, mode, error=None):
        return pre_traffic_hook.check("s-SummarizeFunction", {}, payload(out, error), mode)
    check({"source": "deterministic", "headline": "h"}, "deterministic")
    for out, mode, error in (
        ({"source": "deterministic", "headline": "h"}, "bedrock", None),
        ({"source": "llm", "headline": "h"}, "deterministic", None),
        ({"source": "deterministic"}, "deterministic", None),
        ({"source": "deterministic", "headline": "h"}, "typo", None),
        ({"errorType": "SummaryValidationError"}, "deterministic", "Unhandled"),
    ):
        with pytest.raises(pre_traffic_hook.HookCheckFailed):
            check(out, mode, error)


@pytest.mark.parametrize("variables, source, status", [
    ({"SUMMARY_MODE": "deterministic"}, "deterministic", "Succeeded"),
    ({"SUMMARY_MODE": "bedrock"}, "deterministic", "Failed"),
    ({}, "llm", "Succeeded"),
])
def test_hook_reads_the_mode_from_the_version_under_test(monkeypatch, static_pricing, variables, source, status):
    codedeploy, lamb = Mock(), Mock()
    spec = JSON_SPEC.replace("ScannerFunction", "SummarizeFunction")
    codedeploy.get_deployment.return_value = {"deploymentInfo": {"revision": {"appSpecContent": {"content": spec}}}}
    lamb.get_function_configuration.return_value = {"Environment": {"Variables": variables}}
    lamb.invoke.return_value = payload({"source": source, "headline": "h"})
    monkeypatch.setattr(pre_traffic_hook, "get_client", lambda s, config=None: codedeploy if s == "codedeploy" else lamb)
    monkeypatch.setattr(pre_traffic_hook, "archive_json", lambda value, key: None)
    ctx = SimpleNamespace(invoked_function_arn="arn:aws:lambda:ap-south-1:123456789012:function:hook")
    out = pre_traffic_hook.handler({"DeploymentId": "d-1", "LifecycleEventHookExecutionId": "h-1"}, ctx)
    assert out["status"] == status
    assert lamb.get_function_configuration.call_args.kwargs["Qualifier"] == "4"


def test_deterministic_summary_does_not_trip_the_fallback_alarm(monkeypatch, capsys):
    ev = {**FINAL, "summary": {"value": {"source": "deterministic", "headline": "3 to review."}}}
    result, sent, _, _ = deliver_with(monkeypatch, ev)
    assert "3 to review." in sent[0] and result["summary_source"] == "deterministic"
    assert "SummaryOutcome" not in capsys.readouterr().out


def payload(obj, error=None):
    response = {"Payload": io.BytesIO(json.dumps(obj).encode())}
    if error:
        response["FunctionError"] = error
    return response


@pytest.mark.parametrize("out, ok", [
    ({"scanner": "scan_unattached_eips", "status": "complete", "key": "reports/a.json"}, True),
    ({"scanner": "scan_unattached_eips", "status": "failed", "key": "reports/a.json"}, False),
])
def test_hook_checks_scanner_shape(out, ok):
    if ok:
        pre_traffic_hook.check("p-ScannerFunction", {}, payload(out))
    else:
        with pytest.raises(pre_traffic_hook.HookCheckFailed):
            pre_traffic_hook.check("p-ScannerFunction", {}, payload(out))


def test_hook_rejects_function_error_and_wrong_finalizer_result():
    with pytest.raises(pre_traffic_hook.HookCheckFailed, match="raised"):
        pre_traffic_hook.check("p-ScannerFunction", {}, payload({"errorType": "KeyError"}, "Unhandled"))
    with pytest.raises(pre_traffic_hook.HookCheckFailed):
        pre_traffic_hook.check("p-FinalizerFunction", {"run_id": "hook-1"}, payload({"run_id": "hook-1", "status": "ok"}))
    good = {"run_id": "hook-1", "status": "failed", "delivery": {"archive": True}}
    assert pre_traffic_hook.check("p-FinalizerFunction", {"run_id": "hook-1"}, payload(good)) == good


@pytest.mark.parametrize("invoke_result, status", [
    ({"scanner": "scan_unattached_eips", "status": "complete", "key": "k.json"}, "Succeeded"),
    ({"errorMessage": "boom"}, "Failed"),
])
def test_hook_always_reports_status(monkeypatch, static_pricing, invoke_result, status):
    codedeploy, lamb = Mock(), Mock()
    codedeploy.get_deployment.return_value = {"deploymentInfo": {"revision": {"appSpecContent": {"content": JSON_SPEC}}}}
    lamb.invoke.return_value = payload(invoke_result, None if status == "Succeeded" else "Unhandled")
    monkeypatch.setattr(pre_traffic_hook, "get_client", lambda s, config=None: codedeploy if s == "codedeploy" else lamb)
    ctx = SimpleNamespace(invoked_function_arn="arn:aws:lambda:ap-south-1:123456789012:function:hook")
    out = pre_traffic_hook.handler({"DeploymentId": "d-1", "LifecycleEventHookExecutionId": "h-1"}, ctx)
    assert out["status"] == status
    codedeploy.put_lifecycle_event_hook_execution_status.assert_called_once_with(
        deploymentId="d-1", lifecycleEventHookExecutionId="h-1", status=status)
    assert lamb.invoke.call_args.kwargs["Qualifier"] == "4"


def test_hook_run_metrics_stay_off_run_alarms(monkeypatch, capsys):
    from utils.logging_config import emit_metrics

    monkeypatch.setenv("DEPLOYMENT_ID", "waste-hunter-prod")
    emit_metrics({"status": "failed", "run_id": "hook-d-1"})
    emit_metrics({"status": "ok", "run_id": "abc"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [m["Deployment"] for m in lines] == ["waste-hunter-prod-hook", "waste-hunter-prod"]


# ---------- Starter subset, logging ----------

def test_starter_scanner_subset_validation():
    from scanner.registry import SCANNER_NAMES

    assert requested_scanners({}) == list(SCANNER_NAMES)
    assert requested_scanners({"scanners": ["scan_unattached_eips", "scan_unattached_eips"]}) == ["scan_unattached_eips"]
    for bad in ([], ["nope"], "scan_unattached_eips", [1]):
        with pytest.raises(ValueError):
            requested_scanners({"scanners": bad})


def test_every_log_line_carries_run_context():
    import logging

    bind_log_context(run_id="r1", scanner="scan_x", account_id=None)
    line = json.loads(JsonFormatter().format(logging.makeLogRecord({"msg": "hi", "levelname": "INFO", "name": "t"})))
    assert line["run_id"] == "r1" and line["scanner"] == "scan_x" and "account_id" not in line
    LOG_CONTEXT.clear()


# ---------- workflow and template contract ----------

def test_workflow_summarize_has_retry_catch_and_timeout():
    w = json.loads(Path("infra/workflow.asl.json").read_text())
    states = w["States"]
    assert states["Finalize"]["Next"] == "AfterFinalize"
    assert states["AfterFinalize"]["Choices"][0]["Next"] == "Deliver"
    s = states["Summarize"]
    assert s["TimeoutSeconds"] == 60 and s["Catch"][0]["Next"] == "TemplateSummary"
    assert any("ThrottlingException" in r["ErrorEquals"] and r["MaxAttempts"] == 2 for r in s["Retry"])
    assert states["Attribute"]["Catch"][0]["Next"] == "Summarize"
    assert states["Deliver"]["Next"] == "Outcome"
    # Only $.Payload is selected: a missing path would be an uncatchable States.Runtime.
    assert s["ResultSelector"] == {"value.$": "$.Payload"}


def test_template_canary_alias_wiring_and_scoped_bedrock():
    import yaml

    t = yaml.safe_load(Path("infra/template.yaml").read_text(encoding="utf-8"))
    r = t["Resources"]
    subs = r["Workflow"]["Properties"]["DefinitionSubstitutions"]
    assert subs["ScannerArn"] == {"Ref": "ScannerFunction.Alias"}
    assert subs["FinalizerArn"] == {"Ref": "FinalizerFunction.Alias"}
    for fn in ("ScannerFunction", "FinalizerFunction"):
        pref = r[fn]["Properties"]["DeploymentPreference"]
        assert pref["Type"]["Fn::If"] == ["IsProd", "Canary10Percent5Minutes", "AllAtOnce"]
        assert pref["Hooks"]["PreTraffic"] == {"Ref": "PreTrafficHookFunction"}
        assert "Condition" not in r[pref["Alarms"][0]["Ref"]]
    assert r["PreTrafficHookFunction"]["Properties"]["FunctionName"]["Fn::Sub"].startswith("CodeDeployHook_")
    bedrock = next(s for s in r["SummarizeRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
                   if s.get("Action") == ["bedrock:InvokeModel"])
    assert all("${Bedrock" in res["Fn::Sub"] for res in bedrock["Resource"])
    assert "Condition" not in r["ExecutionFailureAlarm"] and r["PartialAlarm"]["Condition"] == "AlarmsOn"
    assert r["Workflow"]["Properties"]["Logging"]["IncludeExecutionData"] is False
    assert t["Globals"]["Function"]["Tracing"] == "Active"
