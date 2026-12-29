"""Send the run's email after Summarize, once per run, and record the outcome."""

from delivery.s3_archiver import archive_json
from delivery.sns_sender import send_report
from orchestration.run_artifacts import load_attribution, run_base
from reporting.report_builder import build_notification
from utils.aws_factory import get_client
from utils.logging_config import bind_log_context, emit, emit_metrics, setup_logging
from utils.run_store import RunStore, is_transient_stage_error, release_on_failure

logger = setup_logging(__name__)

WORKFLOW_KEYS = {"summary", "summary_error", "attribution", "attribution_error"}
ATTRIBUTION_LINES = 10


def _money(value):
    return f"${value:,.2f}/mo" if isinstance(value, (int, float)) else "unpriced"


def render(result, summary, attribution):
    text = build_notification(result, result.get("archive_uri"))
    if summary.get("source") == "llm":
        lines = ["", "", "Summary (AI-written; costs and IDs come from the report):", summary["headline"]]
        for action in summary.get("top_actions", []):
            who = f"; created by {action['created_by']}" if action.get("created_by") else ""
            lines.append(
                f"- {action['resource_id']} ({action.get('type')}, {_money(action.get('monthly_cost'))}{who}): "
                f"{action['rationale']}"
            )
        if summary.get("risks"):
            lines.append("Risks: " + "; ".join(summary["risks"]))
        text += "\n".join(lines)
    elif summary.get("source") == "deterministic":
        text += "\n\n" + summary.get("headline", "")
    if attribution:
        lines = ["", "", "Who created the top findings (CloudTrail, last 90 days):"]
        for entry in list(attribution.values())[:ATTRIBUTION_LINES]:
            age = entry.get("age_days")
            age = f"{age:.0f} days old" if isinstance(age, (int, float)) else "age unknown"
            who = (
                f"{entry.get('created_by')} via {entry.get('source_ip_type')} at {entry.get('created_at')}"
                if entry.get("attribution") == "found"
                else entry.get("attribution")
            )
            lines.append(f"- {entry.get('id')} ({entry.get('type')}, {_money(entry.get('monthly_cost'))}, {age}): {who}")
        text += "\n".join(lines)
    return text


def handler(event, context):
    result = {k: v for k, v in event.items() if k not in WORKFLOW_KEYS}
    run_id = result["run_id"]
    bind_log_context(run_id=run_id, account_id=result.get("account_id"))
    store = RunStore()
    token, previous = store.acquire(run_id, "deliver")
    if previous is not None:
        return previous
    with release_on_failure(store, run_id, "deliver", token):
        s3 = get_client("s3")
        summary = (event.get("summary") or {}).get("value") or {
            "source": "skipped" if result.get("status") == "failed" else "fallback"
        }
        errors = []
        try:
            attribution = load_attribution(s3, event)
        except Exception as exc:
            if is_transient_stage_error(exc):
                raise
            attribution = {}
            errors.append({"stage": "load_attribution", "type": type(exc).__name__, "error": str(exc)[:1000]})
        notified = False
        try:
            text = render(result, summary, attribution)
            # Pre-traffic hook runs exercise everything except the email itself.
            if not run_id.startswith("hook-"):
                send_report(text, result)
                notified = True
        except Exception as exc:
            if is_transient_stage_error(exc):
                raise
            errors.append({"stage": "send_report", "type": type(exc).__name__, "error": str(exc)[:1000]})
        delivery = dict(result.get("delivery") or {})
        delivery.pop("notification_deferred", None)
        delivery["notification"] = notified
        result["delivery"] = delivery
        result["delivery_errors"] = result.get("delivery_errors", 0) + sum(
            e["stage"] == "send_report" for e in errors
        )
        result["summary_source"] = summary["source"]
        if not notified:
            result["status"] = "failed" if not delivery.get("archive") else (
                "partial" if result.get("status") == "ok" else result.get("status")
            )
        archive_json(
            {"stage": "final", "result": result, "delivery_errors": errors, "summary": summary},
            run_base(result) + "/delivery.json",
        )
        store.finish(run_id, "deliver", token, result)
        # The only place workflow runs report an outcome: status is terminal from here on.
        emit_metrics(result)
        if summary["source"] in {"llm", "fallback"}:
            emit({"SummaryOutcome": (1, "Count")}, {"Result": summary["source"]}, run_id=run_id)
        logger.info("Delivery complete", extra={"result": result})
        return result
