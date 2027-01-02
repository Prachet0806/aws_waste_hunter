#!/usr/bin/env bash
# Create deliberate, cheap waste for demo day. Everything is tagged Project=waste-hunter-demo.
# Run scripts/teardown_demo_waste.sh the same day.
#
#   scripts/seed_demo_waste.sh               # volume, snapshot, EIP, stopped t4g.nano
#   scripts/seed_demo_waste.sh --with-elb    # plus an ALB with no listeners/targets
#   scripts/seed_demo_waste.sh --with-rds    # plus a stopped db.t4g.micro (about 10-20 minutes)
#
# Scanner rules to keep in mind: unattached volumes, unassociated EIPs and stopped databases
# are flagged at once (stopped databases are unpriced, so that run is "partial"). Snapshots must
# be older than MIN_SNAPSHOT_AGE_DAYS (7), load balancers must be 7 days old, and idle EC2/RDS
# need 7 days of metrics, so fresh ones show up as skipped/inventory rather than findings.
set -euo pipefail

REGION="${AWS_REGION:-ap-south-1}"
WITH_ELB=false
WITH_RDS=false
for arg in "$@"; do
  case "$arg" in
    --with-elb) WITH_ELB=true ;;
    --with-rds) WITH_RDS=true ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

aws() { command aws --region "$REGION" "$@"; }
DEMO='{Key=Project,Value=waste-hunter-demo}'
OWNED="$DEMO,{Key=owner,Value=demo},{Key=env,Value=demo},{Key=cost-center,Value=demo}"

echo "Account: $(aws sts get-caller-identity --query Account --output text), region: $REGION"
AZ=$(aws ec2 describe-availability-zones --query 'AvailabilityZones[0].ZoneName' --output text)

VOL=$(aws ec2 create-volume --size 1 --volume-type gp3 --availability-zone "$AZ" \
  --tag-specifications "ResourceType=volume,Tags=[$OWNED]" --query VolumeId --output text)
aws ec2 wait volume-available --volume-ids "$VOL"
echo "volume   $VOL (unattached, 1 GiB gp3)"

# Deliberately missing owner/cost-center so tag compliance flags it.
SNAP=$(aws ec2 create-snapshot --volume-id "$VOL" --description "waste-hunter demo" \
  --tag-specifications "ResourceType=snapshot,Tags=[$DEMO]" --query SnapshotId --output text)
echo "snapshot $SNAP (no owner/cost-center tags)"

EIP=$(aws ec2 allocate-address --domain vpc \
  --tag-specifications "ResourceType=elastic-ip,Tags=[$OWNED]" --query AllocationId --output text)
echo "eip      $EIP (unassociated)"

AMI=$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
  --query Parameter.Value --output text)
INSTANCE=$(aws ec2 run-instances --image-id "$AMI" --instance-type t4g.nano --count 1 \
  --tag-specifications "ResourceType=instance,Tags=[$OWNED]" "ResourceType=volume,Tags=[$OWNED]" \
  --query 'Instances[0].InstanceId' --output text)
aws ec2 wait instance-running --instance-ids "$INSTANCE"
aws ec2 stop-instances --instance-ids "$INSTANCE" >/dev/null
echo "instance $INSTANCE (t4g.nano, stopping)"

if $WITH_ELB; then
  SUBNETS=$(aws ec2 describe-subnets --filters Name=default-for-az,Values=true \
    --query 'Subnets[0:2].SubnetId' --output text)
  # shellcheck disable=SC2086
  LB=$(aws elbv2 create-load-balancer --name waste-hunter-demo-alb --type application \
    --scheme internal \
    --subnets $SUBNETS --tags Key=Project,Value=waste-hunter-demo \
    --query 'LoadBalancers[0].LoadBalancerArn' --output text)
  echo "alb      $LB (no listeners; flagged once it is 7 days old)"
fi

if $WITH_RDS; then
  aws rds create-db-instance --db-instance-identifier waste-hunter-demo-db \
    --db-instance-class db.t4g.micro --engine postgres --allocated-storage 20 \
    --master-username demo --manage-master-user-password --no-publicly-accessible \
    --backup-retention-period 0 --tags Key=Project,Value=waste-hunter-demo >/dev/null
  echo "rds      waste-hunter-demo-db (creating, then stopping; this takes a while)"
  aws rds wait db-instance-available --db-instance-identifier waste-hunter-demo-db
  aws rds stop-db-instance --db-instance-identifier waste-hunter-demo-db >/dev/null
  # The CLI has no waiter for "stopped".
  for _ in $(seq 60); do
    STATUS=$(aws rds describe-db-instances --db-instance-identifier waste-hunter-demo-db \
      --query 'DBInstances[0].DBInstanceStatus' --output text)
    [ "$STATUS" = stopped ] && break
    sleep 15
  done
  echo "rds      waste-hunter-demo-db is $STATUS (AWS restarts it after 7 days)"
  [ "$STATUS" = stopped ] || { echo "Not stopped yet: wait before starting a run" >&2; exit 1; }
fi

echo "Seeded. Trigger a run, then: scripts/teardown_demo_waste.sh"
