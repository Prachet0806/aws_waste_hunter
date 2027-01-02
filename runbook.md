# AWS Waste Hunter operational runbook

## Run health

Use Step Functions execution status, the run's `delivery.json` (the terminal record), EMF application metrics
and Lambda errors. Function LastModified is deployment time, never last invocation.
The starter returns accepted/execution_arn. A successful invocation alone does not
establish a complete scan or delivered notification.

```bash
aws stepfunctions describe-execution --execution-arn <execution-arn>
aws s3 cp s3://<bucket>/reports/<account>/<region>/<run-id>/delivery.json -
aws logs tail /aws/lambda/<stack>-FinalizerFunction --since 1d
```

CloudWatch Logs Insights for structured application records:

```
fields @timestamp, result.run_id, result.status, result.monthly_waste,
       result.unpriced_resources, result.scan_errors, result.delivery_errors
| filter ispresent(result.run_id)
| sort @timestamp desc
```

The stack provisions failed/partial/delivery application alarms, workflow failure/timeout alarms,
Lambda error/throttle/duration alarms, and missing completion after eight daily periods.
Application metrics have Service and Deployment dimensions. Scanner metrics add a bounded
Scanner dimension; run/resource IDs are log fields, never metric dimensions.
The Operations dashboard shows those run, coverage, pricing and scanner-health metrics.
It does not show realized savings or recommendation acceptance because no human feedback
ingestion path exists yet.
Confirm HealthEmail and ReportEmail subscriptions and exercise each alarm in staging.
The missing-completion alarm is provisioned only when the schedule is enabled.
For approved maintenance, disable scheduling and confirm other failure alarms remain active.

For a dedicated sandbox account, deploy `infra/cost-anomaly-sandbox.yaml` once with a
billing/deployment role and an operator email. Confirm the subscription and inspect
detected anomalies in Cost Explorer after spend accrues. This service monitor covers the
whole account; in a shared account the billing owner must use an activated application
cost-allocation tag or cost category to isolate this pipeline's spend.

## Partial and failed runs

1. Inspect scanner_outcomes and errors in findings.json and immutable attempt artifacts.
2. Inspect discovery_complete and per-operation results. Zero candidates with denied
   discovery does not establish zero waste.
3. Missing CPU/network/connections or incomplete coverage suppresses idle classification.
4. Tag-access failures are unassessed compliance, not missing-tag violations.
5. Missing prices remain visible; monthly_waste is a priced subtotal, not a complete bill.
6. Check IAM and throttling codes. Transient scanner errors retry with bounded backoff;
   permanent permission failures retain their evidence and reach finalization.

Do not increase timeouts without measuring supported fleet size and API costs. Each scanner
has a hard Lambda execution boundary; workflow timeout does not cancel the Lambda.
The synchronous local path cannot forcibly cancel blocked Python threads.

## Delivery failures and retries

Normal notification follows full JSON/Markdown archival. If archival fails, notification
explicitly states that no full archive exists. `manifest.json` is a snapshot from
before the email; `delivery.json` records the publication outcome. RunsCompleted, RunsPartial and
RunsFailed are emitted once, after Deliver, so they match `delivery.json`; if Deliver itself
crashes, `ExecutionFailureAlarm` fires instead. If manifest archival itself fails, the run fails and telemetry/history are authoritative.
A notification acknowledgment proves SNS publication, not subscriber receipt.

DynamoDB leases prevent overlapping stage ownership. Completed stages return cached results;
scanner attempts use unique artifact keys. Conditional writes prevent stale owners from
acknowledging another attempt. Scanner and finalizer exceptions release owned leases;
transient persistence errors retry with bounded backoff. Scanner analysis errors retain
attempt evidence before retry. A release failure preserves the original error and lease expiry.
An abrupt timeout can leave a lease until expiry. The 330-second lease and delayed,
single timeout retry allow the prior 270-second scanner or 240-second finalizer Lambda
to stop before a new attempt acquires the stage. Verify this in staging before relying
on automatic recovery. A retry reuses the prepared analysis or completed manifest;
an ambiguous SNS publish can still produce a duplicate notification.
SNS is standard at-least-once delivery and may duplicate after an ambiguous publish
acknowledgment. The stable run_id message attribute lets automated subscribers deduplicate;
human email subscribers should check the run ID before acting.

Repeating the same event identity returns its current outcome. A terminal failed execution
is reported as failed with redrive_required and is not acknowledged as a healthy duplicate.
For an intentional fresh retry, invoke the starter with the same idempotency_key and a
new unique redrive_key. That creates an independent run with new leases and artifacts;
reusing that redrive_key returns the same execution. A successful duplicate returns
completed and does not publish a second report.

The finalizer checks artifact size before reading and has a configurable aggregate budget
from 1 KiB to 64 MiB (16 MiB by default). Oversized artifacts become explicit failed scanner results while the
finalizer continues with the remaining bounded artifacts and produces a partial report.
Permanent read and parse errors also become failed scanner results; transient S3 errors retry.

## Financial review

Prices are list-price opportunities. Check provenance, supported deployment model, unit,
components and unpriced counts. Never use the subtotal as an invoice,
commitment-adjusted savings figure or proof that cleanup saves that exact amount.
Stopped RDS compute is excluded; storage/IOPS require verified rates and quantities.
Snapshot capacity is not billed incremental storage and deleting a snapshot may preserve
shared blocks. Verify costs against billing-backed data before financial commitments.

## Retained data and cleanup

The report bucket and run table use `Retain` deletion policies. Deleting or replacing the
stack therefore does not delete either resource. The bucket is versioned: current report
objects expire after the configured `RetentionDays` (365 by default), and noncurrent
versions expire after 30 days. Lifecycle expiration is asynchronous and must not be treated
as proof that every version or delete marker has disappeared.

For a planned cleanup, the service owner should first confirm the AWS account, region,
stack, bucket and table names; export any manifests and run records subject to audit or
legal retention; obtain the data owner's retention approval; and inspect the bucket's
current lifecycle rules and object versions. Review explicit run prefixes and version IDs
before any manual deletion. Do not use recursive bucket deletion or remove the table as a
shortcut. Confirm lifecycle completion and billing after the approved retention window,
then remove the retained bucket/table only through an approved change process. The runtime
has no S3 or DynamoDB deletion permissions; cleanup is a separate operator responsibility.

## Candidate review before human cleanup

- EC2/RDS: confirm a full observation window, production dependencies, scheduled jobs,
  recovery roles and owner approval. Observe replicas and members individually.
- EBS: verify every attachment and retention. Preserve required recovery copies.
- Snapshots: verify backup/lifecycle ownership, protection tags, sharing, disabled/deprecated
  AMIs, retention, recovery and cross-account dependencies. AMI absence is insufficient.
- LBs: verify protocol metrics, listeners, targets, DNS, fixed responses, rejected requests
  and owner approval. Structural emptiness is a review candidate, not a deletion authorization.
- EIPs: verify association and external allowlist dependencies before releasing addresses.

The application grants and performs no deletion, stop or retagging actions.
Backup snapshots created during a separately approved cleanup must carry a protected tag
and satisfy the organization's retention policy; do not remove them based on age alone.

## Staging, cutover and rollback

Use a distinct staging stack, disable its schedule initially, confirm report/health subscribers,
and run the documented failure/coverage/financial/delivery cases. Test at the declared maximum
fleet size and beyond it. Compare candidates to independently reviewed AWS resources.
Observe one weekly cycle plus targeted runs; verify actual alarms and subscription receipt.

Enable production scheduling only after the release checklist passes. Disable the old schedule
before enabling the new one to avoid duplicate weekly reporting. Keep prior deployment artifacts.
For rollback, disable the new schedule, restore the previously reviewed execution target, and
retain diagnostics. The old version has known classification/cost defects; keep warnings and
operational alarms rather than restoring misleading cleanup recommendations.
Reports and the run table have Retain policies; avoid destroying evidence during rollback.

## Alarms

| Alarm | Meaning | Action |
|---|---|---|
| `SummaryFallbackAlarm` | The AI summary failed (throttle, timeout, bad output, hallucinated ID) and the template email went out | Read `summary_error` in the execution's Summarize/TemplateSummary step; check Bedrock model access in the region; run the LLM eval workflow |
| `ScannerFunctionErrorsAlarm`, `FinalizerFunctionErrorsAlarm` | Lambda errors; during a canary they roll the deployment back | Check the function logs filtered by `run_id`; a rollback during deploy is expected behaviour |
| Pre-traffic hook failure (CodeDeploy deployment `Failed`, stack update rolled back) | The new version failed its fixture invocation | Logs of `CodeDeployHook_<stack>-PreTraffic`; fix forward, nothing reached traffic |
| `ExecutionFailureAlarm` | A Step Functions execution failed | Smoke-test job summary or execution history; manifest in S3 |
| `DeliveryAlarm` | The email could not be published | `delivery.json` for the run; SNS topic policy and subscriptions |
| `FailureAlarm`, `PartialAlarm`, `MissingCompletionAlarm` | Run outcome alarms | See "Partial and failed runs" above |

Staging runs the same alarms and weekly schedule as prod. `EnableAlarms=false` keeps only the
canary/rollback alarms, `ExecutionFailureAlarm` and `SummaryFallbackAlarm`.

## Deployments and manual rollback

A merge to `main` deploys staging, runs the smoke test, waits for approval on the `prod`
environment, then deploys prod with a canary. To roll back by hand:

1. Revert the commit on `main`; the pipeline redeploys the previous code (preferred).
2. Emergency, without the pipeline: point the alias back.
   `aws lambda update-alias --function-name waste-hunter-prod-ScannerFunction --name live --function-version <previous>`
   (same for `FinalizerFunction`). The next pipeline deploy will move it forward again.
3. A stuck CodeDeploy deployment: `aws deploy stop-deployment --deployment-id <id> --auto-rollback-enabled`.

Rollback drill: push a commit that makes the scanner return an invalid shape; the
pre-traffic hook should fail and CodeDeploy should roll back with no traffic shifted.

### Failed smoke test

The stack update has already completed, so the new version is live. Nothing rolls back by
itself. A staging failure blocks prod; fix forward. For prod:

1. Read the job summary and the run's `delivery.json`. A degraded run caused by the account
   (an unpriced finding, a throttled API) is not a bad release: re-run the job.
2. Bad release: re-run the last good run's deploy-prod job. It redeploys that run's build
   through the same approval, hook, canary and smoke test. Builds are kept 30 days.

```bash
gh run list --workflow ci.yml --branch main --status success
gh run view <run-id> --json jobs --jq '.jobs[] | select(.name=="deploy-prod") | .databaseId'
gh run rerun --job <job-id>
```

3. Revert the commit on `main`, or the next merge ships the bad version again.
4. Until then, stop the weekly run if it is due: disable the Starter's EventBridge rule.

Reports and the run table are retained throughout.

## AI summary fallback drill

The pre-traffic hook rejects a model the function cannot call, so deploying a bad model ID
no longer reaches the workflow. Block the model at runtime instead: attach an inline policy
denying `bedrock:InvokeModel` to staging's Summarize role, start a run that has findings,
confirm the template email and `SummaryFallbackAlarm`, then delete the policy.

## OIDC trust rotation

The deploy role trusts only the `staging`/`prod` environments of this repo, on
`refs/heads/main`, from `.github/workflows/ci.yml`; the eval role trusts `main` and
`llm-eval.yml`. After renaming the repo, environments, branch or those files,
redeploy `infra/bootstrap.yaml` by hand with the new `GitHubRepo`. To revoke CI access at
once, delete the deploy role's trust statement (or the role) in IAM; nothing else depends
on it. GitHub's OIDC thumbprints are no longer used for validation by AWS but stay listed.

## First staging update to SummaryMode (one-off)

The January staging stack has a pre-traffic hook that accepts only an AI summary. Update the hook
alone first, or it may reject the new version:

1. `sam build`, then `python scripts/stage_hook_update.py --stack waste-hunter-staging --region ap-south-1`.
   It creates a change set, and deletes it again if anything but the hook and its role would change
   or if the hook's code would not. A role-only update would leave the old hook in place.
2. Run the `execute-change-set` command it prints and wait for `UPDATE_COMPLETE`. Then compare the
   deployed hash with the printed one. Do not continue unless they match; `UPDATE_COMPLETE` alone
   is not proof:
   `aws lambda get-function-configuration --function-name CodeDeployHook_waste-hunter-staging-PreTraffic --query CodeSha256`
3. Make a rollback possible **before** starting the application update. The role
   `waste-hunter-cfn-exec` can read only the bootstrap bucket, but a rollback has to fetch the
   previous packages from the SAM-managed bucket. A successful update never tests this.
   - Run `python scripts/stage_hook_update.py --stack waste-hunter-staging --region ap-south-1 --check`.
     It lists every package the deployed template uses and fails if one is missing. Save the list.
     This proves only that the files exist and that *you* can read them.
   - Grant the role `s3:GetObject` on exactly those ARNs, as an inline policy named
     `TemporaryRollbackAccess` (`aws iam put-role-policy`).
   - Check the role itself. Every result must be `allowed`:
     `aws iam simulate-principal-policy --policy-source-arn <waste-hunter-cfn-exec ARN> --action-names s3:GetObject --resource-arns <ARNs> --query 'EvaluationResults[].[EvalResourceName,EvalDecision]'`
     The simulation does not read the bucket or key policy, so check those for a deny as well.
4. Deploy the application through the pipeline. Keep the grant until the stack reaches
   `UPDATE_COMPLETE`, or until a rollback reaches `UPDATE_ROLLBACK_COMPLETE`.
5. After a successful update, run `--check` again. Once it lists none of the saved ARNs, remove the
   grant: `aws iam delete-role-policy --role-name waste-hunter-cfn-exec --policy-name TemporaryRollbackAccess`.
   After a rollback, keep it for the next attempt.

The bootstrap roles have fixed names and cover one region. A stack in a second region is deployed
with admin credentials and does not qualify the deployment role.

## Health alarm drill

With `EnableAlarms=true` and a confirmed health subscription, publish one `RunsFailed` datapoint
in namespace `AWSWasteHunter` with dimensions `Service=waste-hunter,Deployment=<stack>`.
`FailureAlarm` should go to `ALARM`, send an email and return to `OK`. This proves the alarm
route, not a real failure. It does not prove `MissingCompletionAlarm`, which needs eight days.

## Demo day teardown

`scripts/seed_demo_waste.sh` tags everything `Project=waste-hunter-demo`. The same day, run
`scripts/teardown_demo_waste.sh` (idempotent; exits 1 if anything tagged remains), then
check EC2 -> Volumes, Elastic IPs and Snapshots by hand. RDS can take several minutes to
finish deleting.

`--with-rds` adds a stopped database, which is flagged the same day but has no price unless
`RDS_STORAGE` is configured, so expect a `partial` run. `--with-elb` adds a load balancer with
no listeners. It is flagged only once it is 7 days old; a same-day run just proves it is read.
