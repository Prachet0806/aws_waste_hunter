"""Weekly real-model eval of the Summarize step against the findings fixtures.

Fails (exit 1) on any schema or hallucination check failure. Writes pass rate,
latency and tokens to the GitHub job summary.
"""

import json
import os
import pathlib
import sys

import boto3

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestration.summarize import SummaryValidationError, generate  # noqa: E402
from reporting.action_plan import prioritize  # noqa: E402
from utils.schema import resource_identity  # noqa: E402

CASES = ("small", "large", "excluded", "empty")


def evaluate(client, model_id, fixtures=ROOT / "tests" / "fixtures"):
    rows_out = []
    for case in CASES:
        rows = json.loads((fixtures / f"findings_{case}.json").read_text())["findings"]
        for row in rows:
            row.setdefault("resource_key", resource_identity(row))
        rows = prioritize(rows)
        if not rows:
            # The handler never calls the model for an empty report; nothing to evaluate.
            rows_out.append({"case": case, "ok": True, "note": "no call (empty)"})
            continue
        try:
            summary, usage = generate(rows, {}, client, model_id)
            rows_out.append({"case": case, "ok": True, **usage, "actions": len(summary["top_actions"])})
        except SummaryValidationError as exc:
            rows_out.append({"case": case, "ok": False, "note": str(exc)[:200]})
    return rows_out


def report(results, model_id):
    called = [r for r in results if "latency_ms" in r]
    passed = sum(r["ok"] for r in results)
    lines = [
        f"## LLM eval: `{model_id}`",
        f"Pass rate: **{passed}/{len(results)}**",
        "",
        "| case | ok | latency ms | in tokens | out tokens | note |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(
            f"| {r['case']} | {'yes' if r['ok'] else 'NO'} | {r.get('latency_ms', '')} | "
            f"{r.get('input_tokens', '')} | {r.get('output_tokens', '')} | {r.get('note', '')} |"
        )
    if called:
        lines.append(f"\nAverage latency: {sum(r['latency_ms'] for r in called) / len(called):.0f} ms")
    return "\n".join(lines) + "\n"


def main():
    model_id = os.environ.get("BEDROCK_MODEL_ID", "global.anthropic.claude-haiku-5-5")
    results = evaluate(boto3.client("bedrock-runtime"), model_id)
    text = report(results, model_id)
    print(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(text)
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
