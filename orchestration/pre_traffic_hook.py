"""CodeDeploy PreTraffic gate: invoke the new version with a real, cheap event first.

The prod schedule is weekly, so canary alarms rarely see traffic in the 5-minute
window. This hook is the real correctness check: if it fails, CodeDeploy rolls back
before any traffic moves.
"""

import json
import re
from dataclasses import asdict

from botocore.config import Config as ClientConfig

from delivery.s3_archiver import archive_json
from orchestration.run_artifacts import run_base
from reporting.action_plan import prioritize
from scanner.registry import SCANNER_NAMES
from utils.aws_factory import get_client
from utils.config import Config
from utils.logging_config import bind_log_context, setup_logging

logger = setup_logging(__name__)

HOOK_SCANNER = "scan_unattached_eips"
# A volume that cannot exist: a real CloudTrail lookup and model call, no real resource.
FINDING = {
    "id": "vol-00000000000000000",
    "type": "EBS",
    "reason": "Unattached gp3 volume",
    "monthly_cost": 1.0,
    "tags": {},
    "resource_key": "pre-traffic-hook",
}
TOLERATED_SUMMARY_ERRORS = {
    "SummaryValidationError",
    "ThrottlingException",
    "ServiceUnavailableException",
    "ModelNotReadyException",
    "InternalServerException",
}
# The shared 10 s read timeout would retry a slow invoke into "Stage already running".
INVOKE_CONFIG = ClientConfig(read_timeout=280, retries={"total_max_attempts": 1})


def target(deployment):
    """(function name, version) from the deployment's AppSpec (JSON or YAML text)."""
    revision = deployment["deploymentInfo"]["revision"]
    content = (revision.get("appSpecContent") or revision.get("string") or {}).get("content", "")
    name = re.search(r"""(?<![A-Za-z])Name["']?\s*:\s*["']?([\w-]+)""", content)
    version = re.search(r"""TargetVersion["']?\s*:\s*["']?(\d+)""", content)
    if not name or not version:
        raise ValueError("AppSpec has no function Name/TargetVersion")
    return name.group(1), version.group(1)


def fixture(function_name, deployment_id, account_id):
    config = Config.load()
    base = {"run_id": f"hook-{deployment_id}", "account_id": account_id}
    result = {
        **base,
        "region": config.region,
        "status": "ok",
        "resources": 1,
        "delivery": {"archive": True, "notification": False},
        "delivery_errors": 0,
    }
    # Every scanner "failed": exercises artifact writes and replay leases, no delivery.
    failed_run = {"scanners": SCANNER_NAMES, "outputs": [{"scanner": n} for n in SCANNER_NAMES]}
    fixtures = {
        "ScannerFunction": {**base, "config": asdict(config), "scanner": HOOK_SCANNER},
        "FinalizerFunction": {**base, "config": asdict(config), **failed_run},
        "AttributeFunction": result,
        "SummarizeFunction": result,
        "DeliverFunction": {
            **result,
            "summary": {"value": {"source": "deterministic", "headline": "Pre-traffic check"}},
        },
    }
    name = function_name.rsplit("-", 1)[-1]
    if name not in fixtures:
        raise ValueError(f"No hook fixture for {function_name}")
    return fixtures[name]


class HookCheckFailed(RuntimeError):
    pass


def check(function_name, event, response, mode="bedrock"):
    with response["Payload"] as body:
        out = json.loads(body.read())
    name = function_name.rsplit("-", 1)[-1]
    if response.get("FunctionError"):
        # The workflow falls back on these, so they say nothing about the new version.
        if (
            name == "SummarizeFunction"
            and mode == "bedrock"
            and out.get("errorType") in TOLERATED_SUMMARY_ERRORS
        ):
            logger.warning("Summarize reached the model but fell back: %s", out)
            return out
        raise HookCheckFailed(f"new version raised: {out!r}"[:2000])
    delivery = out.get("delivery") or {}
    ok = {
        "ScannerFunction": lambda: out.get("scanner") == HOOK_SCANNER
        and out.get("status") in {"complete", "partial"}
        and str(out.get("key", "")).endswith(".json"),
        "FinalizerFunction": lambda: out.get("run_id") == event["run_id"]
        and out.get("status") == "failed"
        and delivery.get("archive") is True,
        "AttributeFunction": lambda: out.get("entries") == 1
        and str(out.get("key", "")).endswith("/attribution.json"),
        "SummarizeFunction": lambda: out.get("source")
        == {"bedrock": "llm", "deterministic": "deterministic"}.get(mode)
        and bool(out.get("headline")),
        "DeliverFunction": lambda: out.get("run_id") == event["run_id"]
        and out.get("summary_source") == "deterministic"
        and out.get("delivery_errors") == 0
        and delivery.get("notification") is False,
    }[name]()
    if not ok:
        raise HookCheckFailed(f"unexpected response shape: {out!r}"[:2000])
    return out


def handler(event, context):
    deployment_id = event["DeploymentId"]
    bind_log_context(deployment_id=deployment_id)
    codedeploy = get_client("codedeploy")
    status = "Failed"
    try:
        name, version = target(codedeploy.get_deployment(deploymentId=deployment_id))
        account_id = context.invoked_function_arn.split(":")[4]
        payload = fixture(name, deployment_id, account_id)
        if name.endswith(("-AttributeFunction", "-SummarizeFunction")):
            archive_json({"findings": prioritize([FINDING])}, run_base(payload) + "/findings.json")
        client = get_client("lambda", config=INVOKE_CONFIG)
        mode = "bedrock"
        if name.endswith("-SummarizeFunction"):
            # Ask the version under test, not this function's own settings: both can change in
            # one stack update, and this hook may still be running its previous revision.
            settings = client.get_function_configuration(FunctionName=name, Qualifier=version)
            mode = settings.get("Environment", {}).get("Variables", {}).get("SUMMARY_MODE", mode)
        response = client.invoke(
            FunctionName=name, Qualifier=version, Payload=json.dumps(payload).encode()
        )
        check(name, payload, response, mode)
        logger.info("Pre-traffic check passed for %s:%s", name, version)
        status = "Succeeded"
    except Exception:
        logger.exception("Pre-traffic check failed; CodeDeploy will roll back")
    finally:
        codedeploy.put_lifecycle_event_hook_execution_status(
            deploymentId=deployment_id,
            lifecycleEventHookExecutionId=event["LifecycleEventHookExecutionId"],
            status=status,
        )
    return {"status": status}
