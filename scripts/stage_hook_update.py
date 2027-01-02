"""One-off: prepare a change set that updates only the pre-traffic hook of a deployed stack.

Every function ships the same bundle, so a normal deploy replaces the hook and the functions it
checks together, and the old hook may judge the new code. This reuses the deployed template and
swaps in just the new hook and its role. It never executes the change set.

Usage (after `sam build`): python scripts/stage_hook_update.py --stack waste-hunter-staging --region ap-south-1
"""

import argparse
import base64
import hashlib
import io
import json
import pathlib
import sys
import time
import zipfile

import boto3
import yaml

HOOK, ROLE = "PreTrafficHookFunction", "PreTrafficHookRole"
ROOT = pathlib.Path(__file__).resolve().parents[1]


def hook_only(deployed, new, code_uri):
    """The deployed template with just the hook's code and role replaced."""
    template = json.loads(json.dumps(deployed, default=str))
    template["Resources"][ROLE] = json.loads(json.dumps(new["Resources"][ROLE], default=str))
    template["Resources"][HOOK]["Properties"]["CodeUri"] = code_uri
    return template


def unexpected(changes):
    return sorted(
        c["ResourceChange"]["LogicalResourceId"]
        for c in changes
        if c["ResourceChange"]["LogicalResourceId"] not in (HOOK, ROLE)
        or c["ResourceChange"]["Action"] != "Modify"
        or c["ResourceChange"].get("Replacement", "False") != "False"
    )


def updates_code(changes):
    """A hook listed only because its role changes keeps its old code, so look for Code itself."""
    return any(
        c["ResourceChange"]["LogicalResourceId"] == HOOK
        and any(d.get("Target", {}).get("Name") == "Code" for d in c["ResourceChange"].get("Details", []))
        for c in changes
    )


def packages(template):
    """(bucket, key) of every S3 file a rollback to this template has to read again."""
    found = set()
    for resource in template["Resources"].values():
        for name in ("CodeUri", "DefinitionUri"):
            uri = (resource.get("Properties") or {}).get(name)
            if isinstance(uri, dict):
                found.add((uri["Bucket"], uri["Key"]))
            elif uri:
                found.add(tuple(uri.removeprefix("s3://").split("/", 1)))
    return sorted(found)


def bundle(folder):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            # Fixed mode: a zip made on Windows can otherwise be unreadable inside Lambda.
            entry = zipfile.ZipInfo(path.relative_to(folder).as_posix())
            entry.external_attr = 0o755 << 16
            archive.writestr(entry, path.read_bytes(), zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stack", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--check", action="store_true", help="read-only: compare templates, list packages and stop")
    args = parser.parse_args()
    session = boto3.Session(region_name=args.region)
    cfn = session.client("cloudformation")
    deployed = cfn.get_template(StackName=args.stack, TemplateStage="Original")["TemplateBody"]
    deployed = yaml.safe_load(deployed) if isinstance(deployed, str) else deployed
    new = yaml.safe_load((ROOT / "infra/template.yaml").read_text(encoding="utf-8"))
    bucket = deployed["Resources"][HOOK]["Properties"]["CodeUri"].removeprefix("s3://").split("/")[0]
    if args.check:
        changed = hook_only(deployed, new, "s3://new")
        before = json.loads(json.dumps(deployed, default=str))
        print("artifact bucket:", bucket)
        print("resources that differ:", [k for k in changed["Resources"] if changed["Resources"][k] != before["Resources"][k]])
        print("packages a rollback would need:")
        for package, key in packages(deployed):
            session.client("s3").head_object(Bucket=package, Key=key)
            print(f"  arn:aws:s3:::{package}/{key}")
        return

    build = ROOT / ".aws-sam/build" / HOOK
    if (build / "orchestration/pre_traffic_hook.py").read_bytes().replace(b"\r\n", b"\n") != (
        ROOT / "orchestration/pre_traffic_hook.py"
    ).read_bytes().replace(b"\r\n", b"\n"):
        sys.exit("The build is older than the source: run sam build first")
    body = bundle(build)
    digest = hashlib.sha256(body)
    expected = base64.b64encode(digest.digest()).decode()
    live = session.client("lambda").get_function_configuration(
        FunctionName=f"CodeDeployHook_{args.stack}-PreTraffic"
    )["CodeSha256"]
    key = f"{args.stack}/hook-{digest.hexdigest()[:32]}"
    s3 = session.client("s3")
    s3.put_object(Bucket=bucket, Key=key, Body=body)
    template_key = key + ".template"
    template = hook_only(deployed, new, f"s3://{bucket}/{key}")
    if live == expected and template == json.loads(json.dumps(deployed, default=str)):
        print("Nothing to do: the stack already has this hook, code hash", live)
        return
    s3.put_object(Bucket=bucket, Key=template_key, Body=json.dumps(template).encode())
    stack = cfn.describe_stacks(StackName=args.stack)["Stacks"][0]
    name = f"hook-only-{int(time.time())}"
    cfn.create_change_set(
        StackName=args.stack,
        ChangeSetName=name,
        TemplateURL=f"https://{bucket}.s3.{args.region}.amazonaws.com/{template_key}",
        Parameters=[
            {"ParameterKey": p["ParameterKey"], "UsePreviousValue": True}
            for p in stack.get("Parameters", [])
        ],
        Capabilities=["CAPABILITY_IAM", "CAPABILITY_AUTO_EXPAND"],
    )
    cfn.get_waiter("change_set_create_complete").wait(
        StackName=args.stack, ChangeSetName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
    )
    pages = cfn.get_paginator("describe_change_set").paginate(StackName=args.stack, ChangeSetName=name)
    changes = [c for page in pages for c in page["Changes"]]
    for change in changes:
        detail = change["ResourceChange"]
        print(detail["Action"], detail["LogicalResourceId"], "replacement:", detail.get("Replacement"))
    extra = unexpected(changes)
    if extra or not (updates_code(changes) or live == expected):
        cfn.delete_change_set(StackName=args.stack, ChangeSetName=name)
        sys.exit(f"Change set deleted: it would also change {extra}" if extra
                 else "Change set deleted: it would leave the old hook code in place")
    print("Hook code hash now:", live)
    print("Hook code hash after the update must be:", expected)
    print(f"Only the hook changes. To apply it:\naws cloudformation execute-change-set --region {args.region} "
          f"--stack-name {args.stack} --change-set-name {name}")


if __name__ == "__main__":
    main()
