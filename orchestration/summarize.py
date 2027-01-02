"""AI summary of a finished run. Code picks and ranks the findings; the model explains them.

Any failure raises, and the workflow's Catch falls back to the deterministic template.
"""

import json
import os
import re
import time

from botocore.config import Config as ClientConfig

from orchestration.run_artifacts import load_attribution, ranked_findings
from utils.aws_factory import get_client
from utils.logging_config import bind_log_context, emit, setup_logging
from utils.scan_context import protected

logger = setup_logging(__name__)

TOP_N = 5
MAX_TOKENS = 600
TOOL = "submit_summary"
# One attempt inside the 50 s function; the workflow's Retry owns throttling.
CLIENT_CONFIG = ClientConfig(
    connect_timeout=3, read_timeout=40, retries={"total_max_attempts": 1}
)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "headline": {"type": "string", "description": "One sentence, no dollar amounts."},
        "top_actions": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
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
    "They are already chosen and ranked by fixed rules: return every one of them in top_actions, "
    "and explain its rank in one or two sentences using its priority_factors, reason, age and "
    "creator. Do not re-rank them or argue for a different order. State the factors as plain "
    "facts, without words like 'because' or 'due to'. finding_count is how many findings the "
    "whole report has. Never state dollar amounts, percentages, shares of "
    "cost or any number that is not in that finding; the email adds real costs itself. Do not "
    "explain why a resource became idle unless its reason says so. Name a creator only as "
    "'created by principal-N' with that finding's own created_by label, and say nothing about "
    "creators when it is null. List risks of acting (for example data loss) briefly. "
    f"Answer only by calling {TOOL}."
)
CURRENCY = re.compile(r"[$€£₹]\s?\d|\d\s?(usd|dollars)\b", re.I)
# Costs are never in the prompt, so any share or multiple is invented.
PROPORTION = re.compile(r"%|\bper ?cent|\bhalf\b|\bmajority\b|\bmost of\b|\b(twice|double|triple)\b", re.I)
CAUSAL = re.compile(r"\b(because|caused by|due to|responsible for|result(?:ed|s)? (?:of|from)|accounts? for)\b", re.I)
LABEL = re.compile(r"\bprincipal-\d+\b")
IDENTITY = re.compile(r"arn:aws|\S@\S", re.I)
MADE = r"(?:created|launched|allocated|provisioned|made|owned)"
CREATOR = re.compile(rf"\b{MADE}\s+by\s+(\S+)|(\S+)\s+{MADE}\s+(?:this|it|the|these)\b", re.I)
NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")
WORDS = {w: str(i) for i, w in enumerate("two three four five six seven eight nine ten".split(), 2)}


class SummaryValidationError(ValueError):
    """The model's output failed a check; the workflow falls back to the template."""


def _prompt_rows(rows, attribution):
    """Trim findings for the prompt and replace principal ARNs with stable labels."""
    labels, out = {}, []
    for row in rows:
        entry = attribution.get(row["resource_key"], {})
        creator = entry.get("created_by")
        if creator:
            labels.setdefault(creator, f"principal-{len(labels) + 1}")
        out.append(
            {
                "resource_id": str(row.get("id")),
                "type": row.get("type"),
                "reason": str(row.get("reason", ""))[:300],
                "age_days": round(age) if isinstance(age := row.get("age_days"), (int, float)) else None,
                "tag_keys": sorted((row.get("tags") or {}).keys())[:20],
                "created_by": labels.get(creator),
                "created_via": entry.get("source_ip_type"),
                "attribution": entry.get("attribution"),
                "rank": (row.get("priority") or {}).get("rank"),
                "priority_factors": (row.get("priority") or {}).get("factors", []),
            }
        )
    return out, {label: arn for arn, label in labels.items()}


def _numbers(text):
    text = re.sub(r"\b(" + "|".join(WORDS) + r")\b", lambda m: WORDS[m[0].lower()], text, flags=re.I)
    return set(NUMBER.findall(text))


def _check_claims(text, findings, counts=()):
    """Every number, creator and cause in the text must appear in these prompt findings."""
    if CURRENCY.search(text):
        raise SummaryValidationError("model produced a money figure")
    if PROPORTION.search(text):
        raise SummaryValidationError("model claimed a share or proportion")
    labels = {f["created_by"] for f in findings if f.get("created_by")}
    if IDENTITY.search(text) or not set(LABEL.findall(text)) <= labels:
        raise SummaryValidationError("model named an ungrounded principal")
    for match in CREATOR.finditer(text):
        if (match[1] or match[2]).strip(".,;:()'\"") not in labels:
            raise SummaryValidationError("model claimed an ungrounded creator")
    reasons = " ".join(f["reason"] for f in findings)
    for cause in CAUSAL.findall(text):
        if cause.lower() not in reasons.lower():
            raise SummaryValidationError("model claimed an ungrounded cause")
    bare = LABEL.sub("", text)
    for finding in findings:
        bare = bare.replace(finding["resource_id"], "")
    grounded = _numbers(reasons) | {str(c) for c in counts}
    grounded |= {str(f[k]) for f in findings for k in ("age_days", "rank")}
    if not _numbers(bare) <= grounded:
        raise SummaryValidationError("model produced an ungrounded number")


def validate(output, findings, total):
    """Reject anything not grounded in the findings the model saw.

    shortcut: pattern checks on free prose, not proof of truth; if the weekly eval or
    reviews show claims slipping through, have the model pick reasons from an enum.
    """
    if not isinstance(output, dict) or set(output) - set(SCHEMA["properties"]):
        raise SummaryValidationError("summary is not an object with only the schema's fields")
    headline, actions, risks = (output.get(k) for k in ("headline", "top_actions", "risks"))
    if not isinstance(headline, str) or not headline.strip() or len(headline) > 400:
        raise SummaryValidationError("headline missing or too long")
    if not isinstance(actions, list):
        raise SummaryValidationError("top_actions must be a list")
    if not isinstance(risks, list) or len(risks) > 5 or not all(
        isinstance(r, str) and len(r) <= 400 for r in risks
    ):
        raise SummaryValidationError("risks must be at most 5 short strings")
    by_id = {f["resource_id"]: f for f in findings}
    seen = {}
    for action in actions:
        if not isinstance(action, dict) or set(action) - {"resource_id", "rationale"}:
            raise SummaryValidationError("action is not an object with only the schema's fields")
        rid, why = action.get("resource_id"), action.get("rationale")
        if not isinstance(rid, str) or not isinstance(why, str) or len(why) > 600:
            raise SummaryValidationError("action fields are invalid")
        if rid not in by_id:
            raise SummaryValidationError(f"hallucinated resource_id {rid!r}")
        if rid in seen:
            raise SummaryValidationError(f"duplicate resource_id {rid!r}")
        seen[rid] = dict(action)
        # Checked against its own finding, so one resource's facts cannot back another's.
        _check_claims(why, [by_id[rid]])
    if len(seen) != len(by_id):
        raise SummaryValidationError("model left out a ranked finding")
    types = [f["type"] for f in findings]
    counts = {total, len(findings), *(types.count(t) for t in types)}
    for text in [headline, *risks]:
        _check_claims(text, findings, counts)
    return {"headline": headline.strip(), "top_actions": [seen[rid] for rid in by_id], "risks": risks}


def _restore(text, principals):
    for label, arn in principals.items():
        text = re.sub(rf"\b{re.escape(label)}\b", arn, text)
    return text


def generate(rows, attribution, client, model_id):
    """Call the model once and return (summary, usage). Raises on any failure."""
    # The scan already drops excluded resources; never let one reach the model regardless.
    rows = [r for r in rows if not protected(r.get("tags") or {})]
    total, rows = len(rows), rows[:TOP_N]
    if not rows:
        raise SummaryValidationError("no findings to summarize")
    prompt_rows, principals = _prompt_rows(rows, attribution)
    request = {
        "modelId": model_id,
        "system": [{"text": SYSTEM}],
        "messages": [
            {"role": "user", "content": [{"text": json.dumps({"finding_count": total, "findings": prompt_rows})}]}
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
    summary = validate(calls[0].get("input"), prompt_rows, total)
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
    mode = os.getenv("SUMMARY_MODE", "bedrock")
    if mode not in ("bedrock", "deterministic"):
        raise ValueError(f"Unknown SUMMARY_MODE: {mode!r}")
    if not event.get("resources"):
        suppressed = event.get("suppressed_resources", 0)
        return {
            "source": "deterministic",
            "headline": f"Nothing to act on: all {suppressed} findings are suppressed."
            if suppressed
            else "No waste found in this run.",
            "top_actions": [],
            "risks": [],
        }
    s3 = get_client("s3")
    rows = ranked_findings(s3, event)
    if not rows:
        raise SummaryValidationError("report lists resources but findings.json has none")
    if mode == "deterministic":
        return {
            "source": "deterministic",
            "headline": f"{len(rows)} to review. The order comes from fixed rules; AI summaries are off.",
            "top_actions": [],
            "risks": [],
        }
    model_id = os.environ["BEDROCK_MODEL_ID"]
    summary, usage = generate(rows, load_attribution(s3, event), get_client("bedrock-runtime", config=CLIENT_CONFIG), model_id)
    emit(
        {
            "SummaryLatencyMs": (usage["latency_ms"], "Milliseconds"),
            "SummaryInputTokens": (usage["input_tokens"], "Count"),
            "SummaryOutputTokens": (usage["output_tokens"], "Count"),
        },
        run_id=event.get("run_id"),
    )
    return {"source": "llm", "model": model_id, **summary}
