"""CodeDeploy PreTraffic gate: invoke the new version with a real, cheap event first.

The prod schedule is weekly, so canary alarms rarely see traffic in the 5-minute
window. This hook is the real correctness check: if it fails, CodeDeploy rolls back
before any traffic moves.
"""

import json
import re
from dataclasses import asdict

from scanner.registry import SCANNER_NAMES
from utils.aws_factory import get_client
from utils.config import Config
from utils.logging_config import bind_log_context, setup_logging

logger = setup_logging(__name__)

HOOK_SCANNER = "scan_unattached_eips"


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
    run_id = f"hook-{deployment_id}"
    base = {"run_id": run_id, "account_id": account_id, "config": asdict(Config.load())}
    if function_name.endswith("-ScannerFunction"):
        return {**base, "scanner": HOOK_SCANNER}
    if function_name.endswith("-FinalizerFunction"):
        # Every scanner "failed": exercises artifact writes and replay leases, no delivery.
        return {**base, "scanners": SCANNER_NAMES, "outputs": [{"scanner": n} for n in SCANNER_NAMES]}
    raise ValueError(f"No hook fixture for {function_name}")


class HookCheckFailed(RuntimeError):
    pass


def check(function_name, event, response):
    with response["Payload"] as body:
        raw = body.read()
    if response.get("FunctionError"):
        raise HookCheckFailed(f"new version raised: {raw[:2000]!r}")
    out = json.loads(raw)
    if function_name.endswith("-ScannerFunction"):
        ok = (
            out.get("scanner") == HOOK_SCANNER
            and out.get("status") in {"complete", "partial"}
            and str(out.get("key", "")).endswith(".json")
        )
    else:
        ok = (
            out.get("run_id") == event["run_id"]
            and out.get("status") == "failed"
            and (out.get("delivery") or {}).get("archive") is True
        )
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
        response = get_client("lambda").invoke(
            FunctionName=name, Qualifier=version, Payload=json.dumps(payload).encode()
        )
        check(name, payload, response)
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
