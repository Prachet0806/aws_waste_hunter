"""Version 2 synchronous/manual pipeline and reusable scanner/finalizer stages."""

import concurrent.futures
from copy import deepcopy
import os
import time
import uuid

from compliance.tag_checker import check_tag_compliance, compute_compliance_stats
from cost_engine.estimator import estimate_monthly_waste
from delivery.s3_archiver import archive_json, archive_report
from delivery.sns_sender import send_report
from reporting.action_plan import owner, prioritize
from reporting.report_builder import build_notification, build_report
from scanner.ebs_scanner import scan_unattached_ebs
from scanner.ec2_scanner import scan_idle_ec2
from scanner.eip_scanner import scan_unattached_eips
from scanner.elb_scanner import scan_unused_elb
from scanner.rds_idle_scanner import scan_idle_rds
from scanner.rds_scanner import scan_stopped_rds
from scanner.registry import SCANNER_NAMES
from scanner.snapshot_scanner import scan_orphaned_snapshots
from utils.config import Config
from utils.logging_config import setup_logging
from utils.run_store import is_transient_stage_error
from utils.scan_context import (
    SUPPRESS_REASON,
    SUPPRESS_UNTIL,
    ScanContext,
    activate,
    protected,
    suppression,
)
from utils.schema import resource_identity

logger = setup_logging(__name__)


def scanners():
    return [
        ("scan_unattached_ebs", scan_unattached_ebs),
        ("scan_idle_ec2", scan_idle_ec2),
        ("scan_unused_elb", scan_unused_elb),
        ("scan_stopped_rds", scan_stopped_rds),
        ("scan_idle_rds", scan_idle_rds),
        ("scan_unattached_eips", scan_unattached_eips),
        ("scan_orphaned_snapshots", scan_orphaned_snapshots),
    ]


EXPECTED_SCANNERS = SCANNER_NAMES
MAX_MANIFEST_BYTES = 1024 * 1024
TOP_FINDINGS = 5


def _require_artifact_size(size, limit):
    if size > limit:
        raise ValueError(f"Finalizer artifact exceeds {limit}-byte replay limit")


def run_scanner(name, func, config, account_id, deadline):
    started = time.monotonic()
    scope = ScanContext(name, config, account_id, deadline)
    with activate(scope):
        try:
            scope.check()
            findings = func()
            if not isinstance(findings, list):
                raise TypeError("Scanner must return a findings list")
            fallback_inventory = not scope.inventory
            accepted = []
            for finding in findings:
                finding.setdefault("region", config.region)
                finding.setdefault("account_id", account_id)
                known = scope.inventory.get(resource_identity(finding))
                if known:
                    if known.get("tags_status") == "known":
                        finding["tags"] = known.get("tags", finding.get("tags", {}))
                    finding["tags_status"] = known.get("tags_status", "known")
                elif fallback_inventory:
                    scope.add(dict(finding))
                if finding.get("tags_status") == "unknown":
                    scope.skip(
                        finding.get("id", "unknown"), "exclusion-tags-unverified"
                    )
                    continue
                if protected(finding.get("tags", {})):
                    scope.skip(finding.get("id", "unknown"), "protected resource")
                    continue
                tags = finding.get("tags") or {}
                active, note = suppression(tags)
                if active:
                    # Evaluated, not skipped: coverage stays complete and the report lists it.
                    scope.suppressed.append(
                        {
                            "id": finding.get("id"),
                            "type": finding.get("type"),
                            "resource_key": resource_identity(finding),
                            "finding": finding.get("reason"),
                            "owner": owner(finding),
                            "until": tags[SUPPRESS_UNTIL].strip(),
                            "reason": tags[SUPPRESS_REASON].strip(),
                        }
                    )
                    continue
                if note:
                    finding["suppression_note"] = note
                accepted.append(finding)
            findings = accepted
            result = scope.result(findings, time.monotonic() - started)
            if scope.errors and not scope.inventory and not findings:
                result["status"] = "failed"
        except Exception as exc:
            scope.error(name, exc)
            result = scope.result([], time.monotonic() - started)
            result["status"] = "partial" if scope.inventory else "failed"
    return result


def collect_scanners(items, config, account_id, deadline):
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=config.max_workers)
    futures = {
        executor.submit(run_scanner, name, func, config, account_id, deadline): name
        for name, func in items
    }
    results = []
    try:
        completed, pending = concurrent.futures.wait(
            futures, timeout=max(0, deadline - time.monotonic())
        )
        for future in completed:
            results.append(future.result())
        for future in pending:
            future.cancel()
            results.append(
                {
                    "scanner": futures[future],
                    "status": "failed",
                    "discovery_complete": False,
                    "findings": [],
                    "inventory": [],
                    "skip_reasons": [],
                    "errors": [
                        {
                            "stage": futures[future],
                            "type": "TimeoutError",
                            "error": "stage deadline exhausted",
                        }
                    ],
                }
            )
    finally:
        # Running threads cannot be forcibly cancelled. Production uses isolated
        # Lambda tasks; local callers get a bounded wait and task-local evidence.
        executor.shutdown(wait=False, cancel_futures=True)
    return sorted(results, key=lambda r: r["scanner"])


def _safe_deliver(name, func, report, errors, *, retry_transient=False):
    try:
        func(report)
        return True
    except Exception as exc:
        if retry_transient and is_transient_stage_error(exc):
            raise
        errors.append(
            {"stage": name, "type": type(exc).__name__, "error": str(exc)[:1000]}
        )
        return False


def _summarize_event(event, limit=1000):
    # An allowlist prevents nested credentials or arbitrary payloads reaching logs.
    if not isinstance(event, dict):
        return "<non-object event>"
    return str(
        {k: event[k] for k in ("id", "source", "time", "version") if k in event}
    )[:limit]


def _overall_status(
    scan_errors,
    delivery_errors,
    resources_estimated,
    *,
    successful_scans=None,
    report_built=True,
    delivered=None,
):
    if not report_built or successful_scans == 0 or delivered == 0:
        return "failed"
    if scan_errors or delivery_errors:
        return "partial"
    return "ok"


def _deliver_prepared(
    prepared,
    account_id,
    run_id,
    durable,
    max_prepared_bytes,
    *,
    already_archived=False,
    notify=True,
):
    """Replay one immutable analysis snapshot through delivery and acknowledgment.

    notify=False archives only; the workflow's Deliver step sends the notification
    after the summary exists.
    """
    result = deepcopy(prepared["result"])
    if result.get("run_id") != run_id or result.get("account_id") != account_id:
        raise ValueError("Prepared report does not belong to this run")
    report = prepared["report"]
    scan_errors = list(prepared["scan_errors"])
    successes = prepared["successful_scans"]
    partial = prepared["partial"]
    delivery_errors = []
    prefix = os.getenv("REPORT_PREFIX", "reports").strip("/") or "reports"
    base = f"{prefix}/{account_id}/{result['region']}/{run_id}"
    archive_uri = None
    archived = notified = False
    if report is not None:
        try:
            if durable:
                if not already_archived:
                    archive_json(
                        prepared,
                        base + "/findings.json",
                        on_encoded=lambda size: _require_artifact_size(
                            size, max_prepared_bytes
                        ),
                    )
                key = archive_report(report, key=base + "/report.md")
            else:
                key = archive_report(report)
            archive_uri = f"s3://{os.getenv('REPORT_BUCKET', '')}/{key}"
            archived = True
        except Exception as exc:
            if durable and is_transient_stage_error(exc):
                raise
            delivery_errors.append(
                {
                    "stage": "archive_report",
                    "type": type(exc).__name__,
                    "error": str(exc)[:1000],
                }
            )
        if not archived:
            result["status"] = "partial" if successes else "failed"
        result["delivery_errors"] = len(delivery_errors)
        notified = notify and _safe_deliver(
            "send_report",
            lambda text: send_report(text, result),
            build_notification(result, archive_uri),
            delivery_errors,
            retry_transient=durable,
        )
    result.update(
        archive_uri=archive_uri,
        delivery_errors=len(delivery_errors),
        scan_errors=len(scan_errors),
        delivery={"archive": archived, "notification": notified},
    )
    if not notify:
        result["delivery"]["notification_deferred"] = True
    if report is None or successes == 0 or not (archived or notified):
        result["status"] = "failed"
    elif delivery_errors or scan_errors or partial:
        result["status"] = "partial"
    if durable:
        try:
            archive_json(
                {
                    # Without notify this is a snapshot; Deliver writes the terminal record.
                    "stage": "final" if notify else "finalized",
                    "final_record": "manifest.json" if notify else "delivery.json",
                    "result": result,
                    "scan_errors": scan_errors,
                    "delivery_errors": delivery_errors,
                },
                base + "/manifest.json",
                on_encoded=lambda size: _require_artifact_size(
                    size, MAX_MANIFEST_BYTES
                ),
            )
        except Exception as exc:
            if is_transient_stage_error(exc):
                raise
            result.update(status="failed", manifest_error=str(exc)[:1000])
    if notify:
        # In the workflow, Deliver owns the terminal status and emits these instead.
        from utils.logging_config import emit_metrics

        emit_metrics(result)
    logger.info("Run completed" if notify else "Run finalized", extra={"result": result})
    return result


def finalize(
    results,
    config,
    account_id,
    run_id,
    deadline=float("inf"),
    durable=True,
    prepared=None,
    *,
    notify=True,
    expected=None,
):
    # A run may request a scanner subset (smoke tests); coverage is judged against it.
    expected = list(expected or EXPECTED_SCANNERS)
    if prepared is not None:
        with activate(ScanContext("finalize", config, account_id, deadline)):
            return _deliver_prepared(
                prepared,
                account_id,
                run_id,
                durable,
                4 * config.max_finalizer_total_bytes,
                already_archived=True,
                notify=notify,
            )
    outcomes = {r.get("scanner"): r for r in results}
    discovery_complete = (
        len(results) == len(expected)
        and set(outcomes) == set(expected)
        and all(r.get("discovery_complete") is True for r in results)
    )
    scan_errors = [e for r in results for e in r.get("errors", [])]
    successes = sum(r["status"] != "failed" for r in results)
    findings = [f for r in results for f in r.get("findings", [])]
    suppressed = [s for r in results for s in r.get("suppressed", [])]
    inventory = {}
    for result in results:
        for resource in result.get("inventory", []):
            key = resource.get("resource_key") or resource_identity(resource)
            if key not in inventory or resource.get("tags_status") == "known":
                inventory[key] = resource
    scope = ScanContext("finalize", config, account_id, deadline)
    estimated, total, stats, violations, report = [], None, None, [], None
    with activate(scope):
        try:
            scope.deadline = min(
                deadline - 30, time.monotonic() + config.pricing_seconds
            )
            if successes:
                estimated, total = estimate_monthly_waste(findings)
                estimated = prioritize(estimated)
        except Exception as exc:
            scan_errors.append(
                {
                    "stage": "cost_estimation",
                    "type": type(exc).__name__,
                    "error": str(exc)[:1000],
                }
            )
        scope.deadline = deadline
        try:
            violations = check_tag_compliance(list(inventory.values()))
            stats = compute_compliance_stats(list(inventory.values()), violations)
        except Exception as exc:
            scan_errors.append(
                {
                    "stage": "tag_compliance",
                    "type": type(exc).__name__,
                    "error": str(exc)[:1000],
                }
            )
        unpriced = sum(
            r.get("monthly_cost") is None or not r["pricing"]["complete"]
            for r in estimated
        )
        if len(estimated) != len(findings):
            unpriced = max(unpriced, abs(len(findings) - len(estimated)))
        if findings and total is None:
            unpriced = max(unpriced, len(findings))
        partial = (
            not discovery_complete
            or any(r["status"] != "complete" for r in results)
            or bool(unpriced)
        )
        result = {
            "schema_version": 2,
            "run_id": run_id,
            "account_id": account_id,
            "region": config.region,
            "status": _overall_status(
                scan_errors, [], estimated, successful_scans=successes
            ),
            "resources": len(findings),
            "suppressed_resources": len(suppressed),
            "top_findings": [
                {k: r.get(k) for k in ("id", "type", "monthly_cost", "priority")}
                for r in estimated[:TOP_FINDINGS]
            ],
            "priced_resources": sum(
                r.get("monthly_cost") is not None for r in estimated
            ),
            "inventory_resources": len(inventory),
            "discovery_complete": discovery_complete,
            "discovery_coverage": {
                "expected_scanners": len(expected),
                "reported_scanners": len(results),
                "complete_scanners": sum(
                    r.get("discovery_complete") is True for r in results
                ),
                "missing_scanners": sorted(set(expected) - set(outcomes)),
            },
            "no_metrics": sum(
                any(
                    word in s["reason"].lower()
                    for word in ("metric", "coverage", "cpu")
                )
                for r in results
                for s in r.get("skip_reasons", [])
            ),
            "skipped_resources": sum(len(r.get("skip_reasons", [])) for r in results),
            "unsupported_resources": sum(
                r.get("unsupported_resources", 0) for r in results
            ),
            "failed_discovery_operations": {
                r["scanner"]: r.get("failed_operations", [])
                for r in results
                if r.get("failed_operations")
            },
            "monthly_waste": total,
            "financial_basis": "priced-list-price-subtotal",
            "unpriced_resources": unpriced,
            "pricing_status": "not_applicable"
            if not findings
            else ("complete" if not unpriced and total is not None else "incomplete"),
            "pricing_complete": bool(estimated) and not unpriced and total is not None,
            "pricing_verified": bool(estimated)
            and not unpriced
            and all(
                row["pricing"].get("source") == "live-catalog"
                and row["pricing"].get("rate_evidence")
                and len(row["pricing"].get("components", []))
                == len(row["pricing"]["rate_evidence"])
                and all(
                    evidence.get("sku") and evidence.get("observed_at")
                    for evidence in row["pricing"]["rate_evidence"]
                )
                for row in estimated
            )
            and total is not None,
            "high_waste": total >= config.threshold
            if total is not None and (total >= config.threshold or not partial)
            else None,
            "compliance_percent": stats["percent"] if stats else None,
            "scan_errors": len(scan_errors),
            "delivery_errors": 0,
            "scanner_outcomes": {r["scanner"]: r["status"] for r in results},
            "incomplete_scanners": sum(r["status"] != "complete" for r in results),
        }
        if partial and result["status"] == "ok":
            result["status"] = "partial"
        try:
            scope.check()
            report = build_report(
                estimated,
                total,
                violations,
                scan_errors,
                compliance_stats=stats,
                suppressed=suppressed,
            )
            report = (
                f"Run: {run_id}; scope: {account_id}/{config.region}\n"
                f"Discovery/analysis status: {result['status']}; discovery complete: {discovery_complete}; unpriced: {unpriced}\n"
                f"Scanner outcomes: {result['scanner_outcomes']}\n\n" + report
            )
        except Exception as exc:
            scan_errors.append(
                {
                    "stage": "build_report",
                    "type": type(exc).__name__,
                    "error": str(exc)[:1000],
                }
            )
            result["status"] = "failed"
        prepared = {
            "result": result,
            "scanners": results,
            "findings": estimated,
            "suppressed": suppressed,
            "compliance": stats,
            "violations": violations,
            "scan_errors": scan_errors,
            "report": report,
            "successful_scans": successes,
            "partial": partial,
        }
        return _deliver_prepared(
            prepared,
            account_id,
            run_id,
            durable,
            4 * config.max_finalizer_total_bytes,
            notify=notify,
        )


def handler(event, context):
    config = Config.load()
    logger.info("Run started: %s", _summarize_event(event))
    from utils.aws_factory import get_client

    account_id = (
        os.getenv("ACCOUNT_ID") or get_client("sts").get_caller_identity()["Account"]
    )
    started = time.monotonic()
    remaining = (
        context.get_remaining_time_in_millis() / 1000
        if context and hasattr(context, "get_remaining_time_in_millis")
        else config.scan_seconds + config.pricing_seconds + 60
    )
    deadline = started + max(0, remaining - 5)
    scan_deadline = min(
        started + config.scan_seconds, deadline - config.pricing_seconds - 30
    )
    results = collect_scanners(scanners(), config, account_id, scan_deadline)
    return finalize(
        results,
        config,
        account_id,
        uuid.uuid4().hex,
        deadline,
        durable=os.getenv("REPORT_BUCKET") is not None,
    )
