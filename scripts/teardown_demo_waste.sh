#!/usr/bin/env bash
# Idempotently delete everything tagged Project=waste-hunter-demo, then list what is left.
# Safe to run repeatedly; exits 1 if anything tagged remains.
set -uo pipefail

REGION="${AWS_REGION:-ap-south-1}"
aws() { command aws --region "$REGION" "$@"; }
FILTER=Name=tag:Project,Values=waste-hunter-demo

instances() { aws ec2 describe-instances --filters "$FILTER" \
  Name=instance-state-name,Values=pending,running,stopping,stopped \
  --query 'Reservations[].Instances[].InstanceId' --output text; }
volumes() { aws ec2 describe-volumes --filters "$FILTER" --query 'Volumes[].VolumeId' --output text; }
snapshots() { aws ec2 describe-snapshots --owner-ids self --filters "$FILTER" --query 'Snapshots[].SnapshotId' --output text; }
eips() { aws ec2 describe-addresses --filters "$FILTER" --query 'Addresses[].AllocationId' --output text; }
albs() { aws elbv2 describe-load-balancers --names waste-hunter-demo-alb \
  --query 'LoadBalancers[].LoadBalancerArn' --output text 2>/dev/null; }
dbs() { aws rds describe-db-instances --db-instance-identifier waste-hunter-demo-db \
  --query 'DBInstances[?DBInstanceStatus!=`deleting`].DBInstanceIdentifier' --output text 2>/dev/null; }

ids=$(instances)
if [ -n "$ids" ]; then
  # shellcheck disable=SC2086
  aws ec2 terminate-instances --instance-ids $ids >/dev/null && echo "terminating $ids"
  # shellcheck disable=SC2086
  aws ec2 wait instance-terminated --instance-ids $ids
fi
for arn in $(albs); do aws elbv2 delete-load-balancer --load-balancer-arn "$arn" && echo "deleted $arn"; done
for db in $(dbs); do
  aws rds delete-db-instance --db-instance-identifier "$db" --skip-final-snapshot \
    --delete-automated-backups >/dev/null && echo "deleting $db"
done
for id in $(eips); do aws ec2 release-address --allocation-id "$id" && echo "released $id"; done
for id in $(snapshots); do aws ec2 delete-snapshot --snapshot-id "$id" && echo "deleted $id"; done
for id in $(volumes); do aws ec2 delete-volume --volume-id "$id" && echo "deleted $id"; done

left="$(instances) $(volumes) $(snapshots) $(eips) $(albs) $(dbs)"
if [ -n "${left// /}" ]; then
  echo "Still tagged Project=waste-hunter-demo (RDS may show while deleting): $left"
  exit 1
fi
echo "Nothing tagged Project=waste-hunter-demo remains in $REGION."
