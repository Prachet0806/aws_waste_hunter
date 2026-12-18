"""AI summary of a finished run. The model writes prose; every number comes from the report.

Any failure raises, and the workflow's Catch falls back to the deterministic template.
"""

import json
import os
import re
import time

from orchestration.run_artifacts import load_attribution, ranked_findings
from utils.aws_factory import get_client
from utils.logging_config import bind_log_context, emit, setup_logging
from utils.scan_context import protected

logger = setup_logging(__name__)

TOP_N = 25
MAX_TOKENS = 600
TOOL = "submit_summary"
SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "One sentence, no dollar amounts."},
        "top_actions": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "properties": {
                    "resource_id": {"type": "string"},
                    "rationale": {"type": "string"},
                },
                "required": ["resource_id", "rationale"],
            },
        },
        "risks": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
    },
    "required": ["headline", "top_actions", "risks"],
}
SYSTEM = (
    "You summarize an AWS cost-waste report for an engineer. Use only the findings given. "
    "Pick at most 5 resources worth acting on first and say why in one or two sentences each, "
    "using their reason, age and creator. Never state dollar amounts or other figures that "
    "are not in the input; the email adds real costs itself. Refer to people only by the "
    "principal labels given. List risks of acting (for example data loss) briefly. "
    f"Answer only by calling {TOOL}."
)
CURRENCY = re.compile(r"[$€£₹]\s?\d|\d\s?(usd|dollars)\b", re.I)
DESTRUCTIVE = re.compile(r"\b(delete|terminate|release|remove|destroy|drop)\b", re.I)


class SummaryValidationError(ValueError):
    """The model's output failed a check; the workflow falls back to the template."""


def _prompt_rows(rows, attribution):
    """Trim findings for the prompt and replace principal ARNs with stable labels."""
    labels, out = {}, []
    for row in rows[:TOP_N]:
        entry = attribution.get(row["resource_key"], {})
        creator = entry.get("created_by")
        if creator:
            labels.setdefault(creator, f"principal-{len(labels) + 1}")
        out.append(
            {
                "resource_id": str(row.get("id")),
                "type": row.get("type"),
                "reason": str(row.get("reason", ""))[:300],
                "age_days": row.get("age_days"),
                "tag_keys": sorted((row.get("tags") or {}).keys())[:20],
                "created_by": labels.get(creator),
                "created_via": entry.get("source_ip_type"),
                "attribution": entry.get("attribution"),
            }
        )
    return out, {label: arn for arn, label in labels.items()}


def validate(output, rows):
    """Reject anything not grounded in the findings. Returns the cleaned summary."""
    if not isinstance(output, dict):
        raise SummaryValidationError("summary is not an object")
    headline, actions, risks = (output.get(k) for k in ("headline", "top_actions", "risks"))
    if not isinstance(headline, str) or not headline.strip() or len(headline) > 400:
        raise SummaryValidationError("headline missing or too long")
    if not isinstance(actions, list) or len(actions) > 5:
        raise SummaryValidationError("top_actions must be a list of at most 5")
    if not isinstance(risks, list) or len(risks) > 5 or not all(
        isinstance(r, str) and len(r) <= 400 for r in risks
    ):
        raise SummaryValidationError("risks must be at most 5 short strings")
    by_id = {str(r.get("id")): r for r in rows}
    seen = set()
    for action in actions:
        if not isinstance(action, dict):
            raise SummaryValidationError("action is not an object")
        rid, why = action.get("resource_id"), action.get("rationale")
        if not isinstance(rid, str) or not isinstance(why, str) or len(why) > 600:
            raise SummaryValidationError("action fields are invalid")
        if rid not in by_id:
            raise SummaryValidationError(f"hallucinated resource_id {rid!r}")
        if rid in seen:
            raise SummaryValidationError(f"duplicate resource_id {rid!r}")
        seen.add(rid)
        if protected(by_id[rid].get("tags") or {}) and DESTRUCTIVE.search(why):
            raise SummaryValidationError(f"destructive action on excluded resource {rid!r}")
    for text in [headline, *risks, *(a["rationale"] for a in actions)]:
        if CURRENCY.search(text):
            raise SummaryValidationError("model produced a money figure")
    return {"headline": headline.strip(), "top_actions": actions, "risks": risks}


def _restore(text, principals):
    for label, arn in principals.items():
        text = re.sub(rf"\b{re.escape(label)}\b", arn, text)
    return text


def generate(rows, attribution, client, model_id):
    """Call the model once and return (summary, usage). Raises on any failure."""
    prompt_rows, principals = _prompt_rows(rows, attribution)
    request = {
        "modelId": model_id,
        "system": [{"text": SYSTEM}],
        "messages": [
            {"role": "user", "content": [{"text": json.dumps({"findings": prompt_rows})}]}
        ],
        "inferenceConfig": {"maxTokens": MAX_TOKENS},
        "toolConfig": {
            "tools": [
                {
                    "toolSpec": {
                        "name": TOOL,
                        "description": "Submit the report summary.",
                        "inputSchema": {"json": SCHEMA},
                    }
                }
            ],
            "toolChoice": {"tool": {"name": TOOL}},
        },
    }
    if "anthropic." in model_id:
        # Thinking would spend the token cap; a forced tool call skips it anyway.
        request["additionalModelRequestFields"] = {"thinking": {"type": "disabled"}}
    started = time.monotonic()
    response = client.converse(**request)
    latency_ms = int((time.monotonic() - started) * 1000)
    blocks = response.get("output", {}).get("message", {}).get("content", [])
    calls = [b["toolUse"] for b in blocks if "toolUse" in b and b["toolUse"].get("name") == TOOL]
    if len(calls) != 1:
        raise SummaryValidationError("model did not call the summary tool exactly once")
    summary = validate(calls[0].get("input"), rows)
    by_id = {str(r.get("id")): r for r in rows}
    for action in summary["top_actions"]:
        row = by_id[action["resource_id"]]
        entry = attribution.get(row["resource_key"], {})
        # Deterministic fields are attached by code, never taken from the model.
        action.update(
            rationale=_restore(action["rationale"], principals),
            type=row.get("type"),
            monthly_cost=row.get("monthly_cost"),
            age_days=row.get("age_days"),
            created_by=entry.get("created_by"),
        )
    summary["headline"] = _restore(summary["headline"], principals)
    summary["risks"] = [_restore(r, principals) for r in summary["risks"]]
    usage = response.get("usage", {})
    return summary, {
        "latency_ms": latency_ms,
        "input_tokens": usage.get("inputTokens", 0),
        "output_tokens": usage.get("outputTokens", 0),
    }


def handler(event, context):
    bind_log_context(run_id=event.get("run_id"), account_id=event.get("account_id"))
    if not event.get("resources"):
        return {
            "source": "deterministic",
            "headline": "No waste found in this run.",
            "top_actions": [],
            "risks": [],
        }
    s3 = get_client("s3")
    rows = ranked_findings(s3, event)
    if not rows:
        raise SummaryValidationError("report lists resources but findings.json has none")
    model_id = os.environ["BEDROCK_MODEL_ID"]
    summary, usage = generate(rows, load_attribution(s3, event), get_client("bedrock-runtime"), model_id)
    emit(
        {
            "SummaryLatencyMs": (usage["latency_ms"], "Milliseconds"),
            "SummaryInputTokens": (usage["input_tokens"], "Count"),
            "SummaryOutputTokens": (usage["output_tokens"], "Count"),
        },
        run_id=event.get("run_id"),
    )
    return {"source": "llm", "model": model_id, **summary}
