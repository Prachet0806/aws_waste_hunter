"""Bounded reads of one run's S3 artifacts for the post-finalize workflow steps."""

import json
import os

from utils.schema import resource_identity

FINDINGS_MAX_BYTES = 64 * 1024 * 1024
SMALL_MAX_BYTES = 8 * 1024 * 1024  # attribution.json lists every finding, capped ones too


def load_json(s3, bucket, key, max_bytes):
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


def run_base(result):
    """The run's S3 prefix, rebuilt from validated identity fields, never from input URIs."""
    for name in ("account_id", "region", "run_id"):
        value = result.get(name)
        if not isinstance(value, str) or not value or "/" in value:
            raise ValueError(f"Run identity field {name} is invalid")
    prefix = os.getenv("REPORT_PREFIX", "reports").strip("/") or "reports"
    return f"{prefix}/{result['account_id']}/{result['region']}/{result['run_id']}"


def ranked_findings(s3, result):
    """Findings from findings.json in priority order; by cost if written before ranking existed."""
    prepared = load_json(
        s3, os.environ["REPORT_BUCKET"], run_base(result) + "/findings.json",
        FINDINGS_MAX_BYTES,
    )
    rows = [r for r in (prepared or {}).get("findings", []) if isinstance(r, dict)]
    for row in rows:
        row.setdefault("resource_key", resource_identity(row))
    return sorted(
        rows,
        key=lambda r: (
            (r.get("priority") or {}).get("rank", 0),
            -r["monthly_cost"] if isinstance(r.get("monthly_cost"), (int, float)) else 1,
        ),
    )


def load_attribution(s3, event):
    """attribution.json entries keyed by resource_key, or {} when the step was skipped."""
    key = ((event.get("attribution") or {}).get("value") or {}).get("key")
    if not key:
        return {}
    if not key.startswith(run_base(event) + "/"):
        raise ValueError("Attribution artifact outside the run scope")
    data = load_json(s3, os.environ["REPORT_BUCKET"], key, SMALL_MAX_BYTES) or {}
    return {e["resource_key"]: e for e in data.get("entries", []) if "resource_key" in e}
