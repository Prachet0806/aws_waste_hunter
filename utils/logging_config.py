"""Structured application logs and low-cardinality Embedded Metric Format."""

import json
import logging
import os
import sys
import time

# One invocation at a time per Lambda process, so a module dict (unlike a contextvar)
# also reaches worker threads. Handlers replace it at the start of each invocation.
LOG_CONTEXT = {}


def bind_log_context(**fields):
    """Attach run_id/scanner/account_id to every later log line of this invocation."""
    LOG_CONTEXT.clear()
    LOG_CONTEXT.update({k: v for k, v in fields.items() if v is not None})


class JsonFormatter(logging.Formatter):
    def format(self, record):
        output = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **LOG_CONTEXT,
        }
        if hasattr(record, "result"):
            output["result"] = record.result
        if record.exc_info:
            output["exception"] = self.formatException(record.exc_info)
        return json.dumps(output, default=str, allow_nan=False)


def setup_logging(name=None, force=False):
    root = logging.getLogger()
    level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    if force:
        root.handlers.clear()
    if not root.handlers:
        root.addHandler(logging.StreamHandler(sys.stdout))
    for handler in root.handlers:
        handler.setFormatter(JsonFormatter())
    root.setLevel(level)
    for noisy in ("boto3", "botocore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logger = logging.getLogger(name) if name else root
    logger.setLevel(level)
    return logger


def _deployment(run_id=None):
    deployment = os.getenv("DEPLOYMENT_ID", "local")
    # Pre-traffic hook runs are real but synthetic; keep them off the run alarms.
    return deployment + "-hook" if str(run_id or "").startswith("hook-") else deployment


def emit(metrics, dimensions=None, **properties):
    """Print one EMF record. metrics: {name: (value, unit)}. Never use IDs as dimensions."""
    dimensions = {"Deployment": _deployment(properties.get("run_id")), **(dimensions or {})}
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": "AWSWasteHunter",
                            "Dimensions": [list(dimensions)],
                            "Metrics": [
                                {"Name": name, "Unit": unit}
                                for name, (_, unit) in metrics.items()
                            ],
                        }
                    ],
                },
                **dimensions,
                **properties,
                **{name: value for name, (value, _) in metrics.items()},
            },
            default=str,
            allow_nan=False,
        )
    )


def emit_metrics(result):
    values = {
        "RunsCompleted": int(result["status"] == "ok"),
        "RunsFailed": int(result["status"] == "failed"),
        "RunsPartial": int(result["status"] == "partial"),
        "ScanErrors": result.get("scan_errors", 0),
        "DeliveryErrors": result.get("delivery_errors", 0),
        "UnpricedFindings": result.get("unpriced_resources", 0),
        "Resources": result.get("resources", 0),
        "PricedResources": result.get("priced_resources", 0),
        "InventoryResources": result.get("inventory_resources", 0),
        "NoMetrics": result.get("no_metrics", 0),
        "IncompleteScanners": result.get("incomplete_scanners", 0),
    }
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": "AWSWasteHunter",
                            "Dimensions": [["Service", "Deployment"]],
                            "Metrics": [{"Name": k, "Unit": "Count"} for k in values],
                        }
                    ],
                },
                "Service": "waste-hunter",
                "Deployment": _deployment(result.get("run_id")),
                "run_id": result.get("run_id"),
                **values,
            },
            allow_nan=False,
        )
    )


def emit_scanner_metrics(result, artifact_bytes=0):
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": "AWSWasteHunter",
                            "Dimensions": [["Service", "Deployment", "Scanner"]],
                            "Metrics": [
                                {"Name": "ScannerDuration", "Unit": "Seconds"},
                                {"Name": "ScannerFailures", "Unit": "Count"},
                                {"Name": "ScannerArtifactBytes", "Unit": "Bytes"},
                                {"Name": "SkippedResources", "Unit": "Count"},
                            ],
                        }
                    ],
                },
                "Service": "waste-hunter",
                "Deployment": os.getenv("DEPLOYMENT_ID", "local"),
                "Scanner": result["scanner"],
                "ScannerDuration": result.get("duration", 0),
                "ScannerFailures": int(result["status"] == "failed"),
                "ScannerArtifactBytes": artifact_bytes,
                "SkippedResources": result.get("skipped_count", 0),
            },
            allow_nan=False,
        )
    )


def emit_finalizer_metrics(input_bytes, size_rejections):
    """Publish per-run artifact volume and budget rejects for capacity planning."""
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": "AWSWasteHunter",
                            "Dimensions": [["Service", "Deployment"]],
                            "Metrics": [
                                {"Name": "FinalizerInputBytes", "Unit": "Bytes"},
                                {"Name": "ArtifactSizeRejections", "Unit": "Count"},
                            ],
                        }
                    ],
                },
                "Service": "waste-hunter",
                "Deployment": os.getenv("DEPLOYMENT_ID", "local"),
                "FinalizerInputBytes": input_bytes,
                "ArtifactSizeRejections": size_rejections,
            },
            allow_nan=False,
        )
    )
