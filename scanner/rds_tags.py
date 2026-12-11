"""Fetch RDS tags while preserving per-resource discovery errors."""

import logging

from utils.aws_helpers import normalize_tags
from utils.scan_context import record_error

logger = logging.getLogger(__name__)


def fetch_tags(rds, arns):
    tag_map = {}
    for arn in arns or []:
        if not arn:
            continue
        try:
            response = rds.list_tags_for_resource(ResourceName=arn)
            tag_map[arn] = normalize_tags(
                response.get("TagList", []) or [], source=f"rds:{arn}"
            )
        except Exception as exc:
            record_error("rds-tags", exc)
            logger.warning("Error fetching tags for %s: %s", arn, exc)
            tag_map[arn] = None
    return tag_map
