"""Scanner names and required discovery calls shared by intake and reporting."""

REQUIRED_DISCOVERY = {
    "scan_unattached_ebs": ("describe_instances", "describe_volumes"),
    "scan_idle_ec2": ("describe_instances",),
    "scan_unused_elb": ("describe_load_balancers",),
    "scan_stopped_rds": ("describe_db_clusters", "describe_db_instances"),
    "scan_idle_rds": ("describe_db_instances",),
    "scan_unattached_eips": ("describe_addresses",),
    "scan_orphaned_snapshots": ("describe_images", "describe_snapshots"),
}

SCANNER_NAMES = tuple(REQUIRED_DISCOVERY)
