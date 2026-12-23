import io
import json
from unittest.mock import Mock

import pytest

from scripts import smoke_test


def session(execution="SUCCEEDED", recorded=None, **changes):
    clients = {name: Mock() for name in ("cloudformation", "lambda", "stepfunctions", "s3")}
    clients["cloudformation"].describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "StarterFunction", "OutputValue": "waste-hunter-staging-StarterFunction"},
        {"OutputKey": "ReportBucket", "OutputValue": "bucket"}]}]}
    clients["lambda"].invoke.return_value = {"Payload": io.BytesIO(json.dumps(
        {"status": "accepted", "execution_arn": "arn:exec"}).encode())}
    result = {"run_id": "r", "account_id": "1", "region": "ap-south-1", "status": "ok",
              "delivery": {"archive": True, "notification": True}, "discovery_complete": True,
              "scanner_outcomes": {"scan_unattached_eips": "complete"}, **changes}
    clients["stepfunctions"].describe_execution.side_effect = [
        {"status": "RUNNING"}, {"status": execution, "output": json.dumps(result)}]
    clients["stepfunctions"].get_execution_history.return_value = {"events": [
        {"id": 9, "type": "TaskFailed", "taskFailedEventDetails": {"error": "KeyError", "cause": "x|y"}},
        {"id": 8, "type": "TaskStarted"}]}
    clients["s3"].get_object.return_value = {"Body": io.BytesIO(json.dumps(
        {"result": recorded or result}).encode())}
    return Mock(client=lambda name: clients[name]), clients


def test_success_uses_starter_with_subset_and_checks_manifest(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    sess, clients = session()
    result = smoke_test.run(sess, "waste-hunter-staging", ["scan_unattached_eips"], 600, sleep=lambda s: None)
    sent = json.loads(clients["lambda"].invoke.call_args.kwargs["Payload"])
    assert sent == {"idempotency_key": "smoke-42-1-waste-hunter-staging", "scanners": ["scan_unattached_eips"]}
    assert result["run_id"] == "r"
    clients["s3"].head_object.assert_called_once_with(Bucket="bucket", Key="reports/1/ap-south-1/r/report.md")


def test_failure_writes_history_to_job_summary(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    sess, _ = session(execution="FAILED")
    with pytest.raises(RuntimeError, match="FAILED"):
        smoke_test.run(sess, "s", ["scan_unattached_eips"], 600, sleep=lambda s: None)
    text = summary.read_text()
    assert "| 9 | TaskFailed | KeyError: x\\|y |" in text and "TaskStarted" not in text


@pytest.mark.parametrize("changes, message", [
    ({"status": "partial"}, "status is partial"),
    ({"delivery": {"archive": True, "notification": False}}, "notification was not sent"),
    ({"delivery": {"archive": False, "notification": True}}, "not archived"),
    ({"discovery_complete": False}, "discovery is incomplete"),
    ({"scanner_outcomes": {"scan_unattached_eips": "partial"}}, "scanner outcomes"),
    ({"scanner_outcomes": {}}, "scanner outcomes"),
    ({"recorded": {"run_id": "other"}}, "delivery.json differs"),
])
def test_degraded_runs_fail_the_smoke_test(changes, message):
    sess, _ = session(**changes)
    with pytest.raises(RuntimeError, match=message):
        smoke_test.run(sess, "s", ["scan_unattached_eips"], 600, sleep=lambda s: None)


def test_main_returns_nonzero_on_error(monkeypatch):
    monkeypatch.setattr(smoke_test, "run", Mock(side_effect=RuntimeError("nope")))
    monkeypatch.setattr(smoke_test.boto3, "Session", Mock())
    assert smoke_test.main(["--stack", "s"]) == 1


def test_llm_eval_reports_pass_rate_and_fails_on_hallucination():
    from scripts import llm_eval

    def converse(**request):
        ids = [f["resource_id"] for f in json.loads(request["messages"][0]["content"][0]["text"])["findings"]]
        if ids == ["eipalloc-0e0e0e0e0e0e0"]:
            ids = ["vol-made-up"]
        return {"output": {"message": {"content": [{"toolUse": {"name": "submit_summary", "input": {
            "headline": "h", "top_actions": [{"resource_id": i, "rationale": "Idle."} for i in ids], "risks": []}}}]}},
            "usage": {"inputTokens": 10, "outputTokens": 5}}

    results = llm_eval.evaluate(Mock(converse=converse), "m")
    assert [r["ok"] for r in results] == [True, True, False, True]
    text = llm_eval.report(results, "m")
    assert "Pass rate: **3/4**" in text and "hallucinated" in text
