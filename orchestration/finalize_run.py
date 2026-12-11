"""Read isolated task outputs, finalize evidence, and persist final run status."""

import json
import os
import time

from lambda_handler import MAX_MANIFEST_BYTES, finalize
from utils.aws_factory import get_client
from utils.config import Config
from utils.run_store import RunStore, is_transient_stage_error, release_on_failure


def _load_existing(s3, bucket, key, max_bytes):
    """Read a run-owned artifact if present; never mistake access errors for absence."""
    try:
        size = s3.head_object(Bucket=bucket, Key=key).get("ContentLength")
    except Exception as exc:
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        if code in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise
    if not isinstance(size, int) or size < 0 or size > max_bytes:
        raise ValueError("Existing run artifact exceeds the replay read budget")
    response = s3.get_object(Bucket=bucket, Key=key)
    with response["Body"] as body:
        content = body.read(max_bytes + 1)
    if len(content) != size:
        raise ValueError("Existing run artifact changed during replay")
    return json.loads(content)


def handler(event, context):
    config = Config(**event["config"])
    store = RunStore()
    token, previous = store.acquire(event["run_id"], "finalize")
    if previous is not None:
        return previous
    with release_on_failure(store, event["run_id"], "finalize", token):
        results = []
        s3 = get_client("s3")
        base = f"{os.getenv('REPORT_PREFIX', 'reports').strip('/')}/{event['account_id']}/{config.region}/{event['run_id']}"
        bucket = os.environ["REPORT_BUCKET"]
        expected_prefix = base + "/attempts/"
        for output in event["outputs"]:
            if "key" in output and (
                output.get("bucket") != bucket
                or not output["key"].startswith(expected_prefix)
            ):
                raise ValueError("Artifact reference outside the run scope")
        manifest = _load_existing(
            s3, bucket, base + "/manifest.json", MAX_MANIFEST_BYTES
        )
        if manifest is not None:
            result = manifest["result"]
            if (
                result.get("run_id") != event["run_id"]
                or result.get("account_id") != event["account_id"]
                or result.get("region") != config.region
            ):
                raise ValueError("Existing manifest does not belong to this run")
            store.finish(event["run_id"], "finalize", token, result)
            return result
        prepared = _load_existing(
            s3,
            bucket,
            base + "/findings.json",
            4 * config.max_finalizer_total_bytes,
        )
        if prepared is not None:
            result = finalize(
                [],
                config,
                event["account_id"],
                event["run_id"],
                time.monotonic()
                + max(0, context.get_remaining_time_in_millis() / 1000 - 5),
                prepared=prepared,
            )
            store.finish(event["run_id"], "finalize", token, result)
            return result
        remaining_bytes = config.max_finalizer_total_bytes
        observed_bytes = 0
        size_rejections = 0
        for output in event["outputs"]:
            if "key" not in output:
                results.append(
                    {
                        "scanner": output["scanner"],
                        "status": "failed",
                        "findings": [],
                        "inventory": [],
                        "errors": [
                            {
                                "stage": output["scanner"],
                                "type": "TaskFailure",
                                "error": "isolated task failed; inspect execution history",
                            }
                        ],
                    }
                )
                continue
            if output["bucket"] != os.environ["REPORT_BUCKET"] or not output[
                "key"
            ].startswith(expected_prefix):
                raise ValueError("Artifact reference outside the run scope")
            try:
                size = s3.head_object(Bucket=output["bucket"], Key=output["key"]).get(
                    "ContentLength"
                )
                if not isinstance(size, int) or size < 0:
                    raise ValueError(
                        "Artifact size unavailable; refusing an unbounded read"
                    )
                observed_bytes += size
                if size > remaining_bytes:
                    size_rejections += 1
                    results.append(
                        {
                            "scanner": output["scanner"],
                            "status": "failed",
                            "findings": [],
                            "inventory": [],
                            "errors": [
                                {
                                    "stage": "artifact_read",
                                    "type": "ArtifactSizeLimit",
                                    "error": f"artifact requires {size} bytes; remaining budget is {remaining_bytes}",
                                }
                            ],
                        }
                    )
                    continue
                response = s3.get_object(Bucket=output["bucket"], Key=output["key"])
                with response["Body"] as body:
                    content = body.read(remaining_bytes + 1)
                if len(content) != size or len(content) > remaining_bytes:
                    raise ValueError(
                        "Artifact size changed or exceeded the finalizer read budget"
                    )
                parsed = json.loads(content)
                if (
                    not isinstance(parsed, dict)
                    or parsed.get("scanner") != output["scanner"]
                ):
                    raise ValueError("Scanner artifact identity is invalid")
                if parsed.get("status") not in {"complete", "partial", "failed"}:
                    raise ValueError("Scanner artifact status is invalid")
                if output.get("status") and parsed["status"] != output["status"]:
                    raise ValueError("Scanner artifact status differs from task output")
                if any(
                    not isinstance(parsed.get(name), list)
                    or any(not isinstance(item, dict) for item in parsed[name])
                    for name in ("findings", "inventory", "errors")
                ):
                    raise ValueError("Scanner artifact collections are invalid")
                remaining_bytes -= len(content)
                results.append(parsed)
            except Exception as exc:
                if is_transient_stage_error(exc):
                    raise
                results.append(
                    {
                        "scanner": output["scanner"],
                        "status": "failed",
                        "findings": [],
                        "inventory": [],
                        "errors": [
                            {
                                "stage": "artifact_read",
                                "type": type(exc).__name__,
                                "error": str(exc)[:1000],
                            }
                        ],
                    }
                )
        from utils.logging_config import emit_finalizer_metrics

        emit_finalizer_metrics(observed_bytes, size_rejections)
        result = finalize(
            results,
            config,
            event["account_id"],
            event["run_id"],
            time.monotonic()
            + max(0, context.get_remaining_time_in_millis() / 1000 - 5),
        )
        store.finish(event["run_id"], "finalize", token, result)
        # Terminal application outcomes are explicit; the workflow chooses Fail.
        return result
