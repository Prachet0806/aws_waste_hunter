# AWS Waste Hunter

*aws_waste_hunter*

A read-only FinOps scanner that **reports what it cannot know as clearly as what it found**. It finds review candidates across EC2, EBS, RDS, load balancers, Elastic IPs, and snapshots, then estimates list-price exposure. Incomplete coverage or pricing never becomes a low-waste claim. It never deletes, stops, or retags resources.

```mermaid
flowchart LR
  S[Scan: 7 isolated scanners] --> F[Finalize: price, report, archive]
  F -->|status failed| D
  F --> A[Attribute: CloudTrail creator]
  A --> M[Summarize: Bedrock, validated]
  M -->|any error| T[TemplateSummary]
  M --> D[Deliver: SNS email]
  T --> D
  D --> O{Outcome}
```

**LLM explains, deterministic core decides.** Code ranks the findings; the model writes the
headline and explains the top five. It never produces numbers: costs, counts and IDs are
attached by code from the report, every `resource_id` it returns must exist in the
findings, and every ranked finding must be explained. Its prose is checked
too: money, percentages and shares are rejected, and any other number, creator or stated
cause must appear in the finding it is about. These are pattern checks, not proof that
every sentence is true, so read the summary as a pointer into the report. Any failure (throttling, timeout, bad JSON, a hallucinated ID)
falls back to the deterministic template email and fires `SummaryFallbackAlarm`.

`SummaryMode=deterministic` turns the model off on purpose: no Bedrock client is created, the
rule-based email goes out, and `SummaryFallbackAlarm` stays quiet. Staging uses it while the
account has no model access. The default is `bedrock`.

**What's different**

- **Unknowns stay unknown.** Unpriced rows are null; `high_waste` is null if discovery or pricing is incomplete. Failed live price lookup does not use illustrative prices.
- **Runs are idempotent.** Duplicate triggers reuse an execution, redrive requires a key, S3 reports reject conflicting overwrite, and DynamoDB acknowledgment is conditional.
- **Safe to run.** The IAM policy omits cleanup permissions, deployments are gated by a pre-traffic check and canary, and scanners have isolated timeouts.

**Evidence:** An 80% coverage gate, botocore Stubber contract tests, and an opt-in multi-region release gate against direct AWS inventory reads. A live staging run on 2027-01-01 passed end to end
except the Bedrock summary, which is blocked at account level; the template email went out
instead. See [the results](NEXT_STEPS_PLAN.md#live-aws-staging-test-2027-01-01).

**Not claimed:** Invoice-accurate costs or realized savings.

## Production architecture

EventBridge -> starter Lambda -> Step Functions Standard -> isolated scanner Lambda tasks
-> S3 attempt artifacts -> finalizer Lambda (complete JSON/Markdown archive and manifest)
-> attribute (CloudTrail `LookupEvents`, top 50 findings by cost) -> summarize (Bedrock
Converse, forced tool output, 60 s timeout, retry then catch) -> deliver (SNS email, once
per run via a DynamoDB lease, `delivery.json`).

Attribution runs after Finalize because costs, and so the "top 50 by cost" cap, only exist once findings are priced. It uses only the free 90-day
event history (no trail). Older resources are labelled `unavailable (beyond 90-day
history)`, lookups past the cap `skipped (cap)`, and searches cut short `incomplete (page
limit reached)` or `incomplete (time budget)`. CloudTrail records a disk made by a server
launch only under the server, so an attached volume falls back to the `RunInstances` event
within five minutes of its creation; once detached it stays `not found`.
`history_exhausted` in `attribution.json` is true only when the whole window was searched;
nothing is guessed. Principal ARNs are replaced with `principal-N` labels before the prompt and restored in the email.

Observability: X-Ray active tracing on every function and the state machine (one service
map per run), JSON Lambda logs where every line carries `run_id`, `scanner` and
`account_id`, state machine logs at `ERROR` without execution data, and EMF metrics whose
only dimensions are `Service`, `Deployment`, `Scanner` and `Result`, never IDs.

The workflow runs seven scanner tasks with concurrency four. Every task is
invoked through its function's `live` alias so CodeDeploy can shift traffic; an execution that spans
a deployment may run later tasks on the new version. Each scanner has a
270-second Lambda timeout and a 300-second workflow timeout. The finalizer has a
separate 240-second Lambda timeout. Workflow task timeout does not cancel a running
Lambda; the function timeout is the hard execution boundary. Local threaded scans
use a shared deadline and isolated evidence but cannot kill arbitrary blocked threads.
Each timed-out task has one delayed retry after the 330-second stage lease expires;
the workflow has a 3,600-second overall timeout. Validate this recovery in staging.

## Supported discovery and limitations

- EC2: seven-day CPU plus both network metrics; recent/incomplete histories are skipped.
- EBS: available volumes and volumes whose every attachment is on a stopped instance.
- Elastic IPs: unassociated addresses using the nonpageable DescribeAddresses API.
- ALB/NLB/Classic LB: corroborated traffic or structural review candidates; sparse data
  alone is insufficient. DNS/dependency review and owner approval remain necessary.
- RDS: stopped clusters/instances and idle running instances. Cluster compute is never
  counted again alongside its members.
- Snapshots: old snapshots unreferenced by owned AMIs, including disabled/deprecated AMIs.
  Backup/DLM/protection tags and shared snapshots are excluded. This is not proof that
  a snapshot is disposable; retention, recovery and cross-account dependencies require review.

Scope is one account and configured region. Inventory compliance includes active resources
returned by these discovery operations, not all AWS services. Failed tag retrieval is
unassessed rather than a missing-tag violation. Discovery completeness and unknown costs
are always separate from zero findings.
For multi-region qualification, deploy the same staging stack in each region and verify
each regional execution. A single execution does not claim account-wide coverage.

## Acting on findings

**Ranking.** Fixed rules in `reporting/action_plan.py`, not the AI, decide what to act on
first. Each finding gets points out of 10; ties go to the higher cost.

| Points | 0 | 1 | 2 | 3 | 4 |
|---|---|---|---|---|---|
| Monthly cost | unpriced or under $0.01 | under $5 | $5+ | $25+ | $100+ |
| Evidence | | inferred from usage or references | unused state seen directly | | |
| Undo | no | from a backup | easily | | |
| Age | unknown or under 30 days | 30+ days | 90+ days | | |

Age is time since creation, not idle time. EC2 and Elastic IPs show it as unknown: AWS
reports only an instance's last launch, and nothing for addresses. The email lists the top
five with their reasons even when the AI step fails; the AI explains that list and cannot
change or reorder it.

**Plans.** `report.md` groups findings by `owner` tag. Each one lists checks to do first, the
exact AWS CLI commands, and whether the action can be undone. The service never runs these
commands and has no permission to.

**Suppression.** Two tags hide a finding until a date (inclusive, UTC):

```text
waste-hunter:suppress-until  = 2027-03-31
waste-hunter:suppress-reason = DR standby, reviewed by platform team
```

Suppressed findings are listed in the report with their reason, owner and end date, and
counted in the email, but not priced. An expired, undated or reasonless suppression is ignored
and the finding returns with a note. Anyone who can tag a resource can suppress it. For a
permanent exclusion use `waste-hunter:exclude=true`, which is not listed.

## Financial interpretation

`monthly_waste` is a legacy field name for the priced monthly list-price subtotal.
It is not an AWS invoice or realized savings. Unknown prices are null on individual rows;
`unpriced_resources` and `pricing_complete` disclose gaps. A subtotal below the alert
threshold cannot establish low waste when coverage or pricing is incomplete; `high_waste`
is then null. No usable scan/estimation produces a null subtotal.
`pricing_status` is `not_applicable` when there are no findings to price, `complete`
when all findings have complete prices, and `incomplete` otherwise. Empty findings
do not establish catalog verification.

Static defaults are illustrative approximations, not dated current regional quotes.
The SAM stack defaults to live catalog pricing. A failed live lookup remains unpriced;
it never substitutes the illustrative static table. Static mode is an explicit local or
demo setting and cannot satisfy the release pricing-evidence gate.
Unknown EC2 types are unpriced. Live catalog prices require an unambiguous SKU/unit match.
Linux/shared/on-demand EC2 and supported single-AZ RDS engines form the compute baseline.
Aurora, Multi-AZ and unsupported configurations remain explicitly unpriced until a
supported deployment-specific rate is supplied/implemented. Commitments and discounts
are excluded. LB base-rate estimates exclude reserved capacity and usage charges.

Stopped RDS compute is excluded. Optional `RDS_STORAGE`/`RDS_IOPS` configuration can price
known provisioned storage; backup attribution remains incomplete. Snapshot VolumeSize is
never used as billed incremental storage. Snapshot costs remain unknown unless
`billed_storage_gb` is supplied with trustworthy billing evidence.
The former scalar `RDS` pricing override was never used in a calculation and is now rejected.

Pricing overrides support scalar legacy EBS rates or per-type rates, plus optional
`EBS_IOPS`, `EBS_THROUGHPUT`, `RDS_STORAGE` and `RDS_IOPS` tables.
Exact deployment overrides can use `EC2_CONFIGS` keys
`region|platform|tenancy|purchasing|instance_type` and `RDS_CONFIGS` keys
`region|engine|instance_class|Single-AZ` (or `Multi-AZ`); their values are verified
USD/month compute rates and are labeled configured-deployment-rate. Quantities, units and
finite nonnegative rates are validated. Example (illustrative, operator must verify):

```json
{"EBS":{"gp3":0.08},"EBS_IOPS":{"gp3":0.005},"EBS_THROUGHPUT":{"gp3":0.04}}
```

## Development

Use Python 3.12. Install into a virtual environment rather than the source directory:

```bash
python -m venv .venv
# Activate .venv for your shell
python -m pip install -r requirements-dev.txt
python -m pytest --cov --cov-branch --cov-report=term-missing --cov-fail-under=80
```

The production dependency graph is pinned in `requirements.lock`; test dependencies
are separate. Unit tests block network access. SDK-contract tests use botocore Stubber.
Staging tests are skipped unless explicitly enabled. The test scripts run the same
coverage gate; they do not silently install dependencies.

## CI/CD

```mermaid
flowchart LR
  PR[Pull request] --> T1[test: pytest 80%, ruff, cfn-lint, pip-audit, sam build]
  M[Push to main] --> T2[test + upload build] --> S[deploy-staging: OIDC, sam deploy, smoke test]
  S --> AP{Your approval} --> P[deploy-prod: canary + pre-traffic hook, smoke test]
```

Nothing touches AWS from a pull request. Staging and prod deploy the same uploaded build.
GitHub assumes `waste-hunter-gha-deploy` through OIDC. The trust policy itself requires the
`staging` or `prod` environment, `refs/heads/main`, and `ci.yml` as the workflow, so a
workflow edited on another branch cannot assume it. CloudFormation runs as `waste-hunter-cfn-exec`. Both come from
`infra/bootstrap.yaml`, which is deployed by hand once and never by the pipeline:

```bash
aws cloudformation deploy --stack-name waste-hunter-bootstrap --region ap-south-1 \
  --template-file infra/bootstrap.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides BudgetEmail=<you@example.com>
aws cloudformation describe-stacks --stack-name waste-hunter-bootstrap --query 'Stacks[0].Outputs'
```

Copy the outputs into GitHub repository variables (none are secret): `GHA_DEPLOY_ROLE_ARN`,
`CFN_EXEC_ROLE_ARN`, `ARTIFACT_BUCKET`, `LLM_EVAL_ROLE_ARN`, and `AWS_REGION=ap-south-1`.

Required GitHub settings (IAM trusts whatever reaches `main`, so these protect `main`):

1. Settings -> Environments: create `staging` and `prod`. On **both**, set Deployment
   branches to "Selected branches" with only `main`. On `prod`, add yourself as required reviewer.
2. Settings -> Rules: a ruleset on `main` that requires a pull request and the `test`
   check, and blocks force pushes and deletion. This is what protects `ci.yml` itself.

Last, set the repository variable `DEPLOY_ENABLED` to `true`. Until then pushes to `main` run
the tests only, and both deploys and the weekly eval are skipped. Do it after the two steps
above: GitHub creates a missing `prod` environment with no reviewer on its first deploy.
Delete the variable or set anything else to pause deploys.

Actions are pinned to commit SHAs; Dependabot (`.github/dependabot.yml`) proposes updates.

Prod Scanner and Finalizer deploy with `Canary10Percent5Minutes`. Because the schedule is
weekly, the canary alarm rarely sees traffic, so a CodeDeploy pre-traffic hook invokes the
new version first (Scanner: a real EIP scan; Finalizer: an all-scanners-failed run that
exercises S3 and the lease table) and rolls back before traffic moves if the result is
wrong. Attribute, Summarize and Deliver go through the same hook, then switch all at once:
it runs a real CloudTrail lookup, a summary in the new version's own `SummaryMode` (a real
model call for `bedrock`) and a delivery that skips only the email. A stack's first deploy has no old version to shift from, so there only the smoke
test applies. Hook runs emit metrics under `<stack>-hook` so they never trip run alarms.

The smoke test (`scripts/smoke_test.py`) invokes the real Starter with a two-scanner subset
and a fresh idempotency key and waits for `SUCCEEDED`. It fails on anything short of a clean
run: status other than `ok`, incomplete discovery or scanner, or a missing archive or
notification (so an unpriced finding also fails it). It does not roll back by itself; see
"Failed smoke test" in `runbook.md`. On failure it
writes the execution's failed history events to the job summary. A prod smoke run sends a
(small) report email to subscribers.

`.github/workflows/llm-eval.yml` runs weekly against the real model with a role that can
only call `bedrock:InvokeModel` on one model, and fails on any schema or hallucination check.

### Cost

| Item | Steady state |
|---|---|
| Lambda, Step Functions, DynamoDB, S3, SNS | cents (weekly run) |
| CloudWatch alarms: about 16 each in prod and staging | about $2.20/month |
| X-Ray, logs (7/30-day retention) | under $0.50/month |
| Bedrock Claude Haiku 5.5, about 50 calls/month | about $0.03/month |
| CloudTrail event history | free (no trail is created) |

The bootstrap stack adds a $10/month budget with alerts at 50/80/100% actual and 100%
forecast. Demo day (`scripts/seed_demo_waste.sh`, same-day teardown) stays under $2.

## Manual build and deploy

Install Docker and AWS SAM CLI. Build native dependencies inside the Lambda Linux image:

```bash
sam validate --lint --template-file infra/template.yaml
sam build --use-container --template-file infra/template.yaml
python scripts/validate_artifact.py .aws-sam/build/FinalizerFunction
sam deploy --guided --template-file .aws-sam/build/template.yaml
```

The allowlisted builder excludes .env, Git metadata, AWS credentials, tests and coverage.
Never install dependencies into the source tree or zip the entire checkout.
The stack defaults to a disabled schedule. `samconfig.toml` holds the staging and prod
settings. Subscribe report/health addresses to the stack's topics by hand in the SNS
console (CloudFormation leaves subscriptions it did not create alone), so no address
appears in the public repo or Actions logs; `ReportEmail`/`HealthEmail` remain available
for manual stacks. `KmsKeyArn` optionally
selects a customer-managed S3 key. `PricingJson`, `RequiredTags` and
`ExcludedTagsJson` configure verified rates and governance policy. Reports and run state are retained on stack deletion.
Review retention requirements before deployment; default artifact retention is 365 days.

`AWS_REGION` and `AWS_DEFAULT_REGION` are runtime-provided reserved Lambda variables.
Use `SCAN_REGION` for application configuration. Infrastructure grants reporting writes
only to this stack's bucket prefix, table and report topic. Necessary describe/list
operations use wildcard resources where AWS requires them. No cleanup permissions exist.

## Configuration

See `env.example`. Production values are provisioned by SAM; local .env files are not
loaded automatically. Missing or invalid configuration is an operational failure.
The deployed workflow snapshots validated scan settings at execution start.
`PRICING_MODE` selects `static` or `live`. `MIN_METRIC_COVERAGE` defaults to 0.9;
`MIN_OBSERVATION_DAYS` defaults to seven. Exemptions are explicit tag/value rules.
Inventory has a configurable cap and exceeding it marks incomplete coverage.
Each attempted discovery API is recorded with its outcome. Metric calls with inadequate
coverage make the scanner incomplete even when the API returned successfully.

## Results and artifacts

Version 2 results preserve compatible legacy field names while correcting their semantics:

- status: ok, partial or failed, based on useful stages and actual delivery outcomes.
- resources: discovered candidate count; priced_resources is separate.
- inventory_resources and compliance assessed/unassessed counts describe the denominator.
- no_metrics covers missing metric evidence; skipped_resources includes intentional exclusions.
- scanner_outcomes records every requested scanner.
- discovery_complete and discovery_coverage expose full scanner coverage at run level;
  a missing, failed or incomplete scanner makes the run partial.
- failed_discovery_operations is separate from unsupported_resources; operation_details
  includes attempt and page counts so partial pagination remains inspectable.
- pricing.rate_evidence records the catalog SKU, rate code, unit, effective date,
  observation time, region and price-defining attributes when available.
  pricing_verified requires complete live catalog evidence for every priced component
  and at least one priced finding.
- archive_uri points to the actual full report; delivery records archive/notification outcomes.

Scheduled invocation returns `accepted`, run_id and execution_arn, not a final report.
Manual `lambda_handler.handler` remains synchronous. This is an intentional interface
change; migrate consumers to workflow output or `delivery.json`.

Duplicate starter events return the existing execution state: running executions remain
`accepted`, successful executions return `completed`, and failed/timed-out/aborted
executions return `failed` with `redrive_required`. To deliberately run a fresh attempt,
resend the original `idempotency_key` with a new unique `redrive_key`. Reusing the same
redrive key is idempotent. A redrive gets a new run ID, artifacts and leases; it is a new
full scan, not Step Functions' in-place redrive. DynamoDB stage acknowledgments are
conditional and cached, while deterministic S3 report keys reject overwrites unless the
existing content hash matches. SNS uses standard at-least-once delivery; consumers can
deduplicate using the stable `run_id` message attribute.

The stack's CloudWatch dashboard graphs run outcomes, findings and inventory counts,
pricing coverage, scan/delivery errors and per-scanner failures. It measures candidates
and pricing coverage; it does not yet record human acceptance, cleanup or realized savings.

Artifacts are under `reports/<account>/<region>/<run_id>/`:

- attempts/<scanner>/<lease>.json: immutable evidence for each attempt.
- findings.json: immutable prepared analysis, full scanner outputs, priced findings,
  compliance and report text used for delivery retries. Its write limit matches the
  bounded retry read limit.
- report.md: complete ranked report with a plan per finding, never truncated at 500 rows.
- manifest.json: snapshot written by Finalize, before the email (`stage: finalized`,
  `final_record: delivery.json`). Its status and `delivery.notification` are not terminal.
- attribution.json: who created each finding, and how complete each lookup was.
- delivery.json: the terminal record (`stage: final`): final status, notification outcome
  and summary. Use this one for delivery status. The synchronous local path has no Deliver
  step, so there manifest.json is final.

Finalization reads at most `MAX_FINALIZER_INPUT_BYTES` (16 MiB by default,
configurable from 1 KiB to 64 MiB) across scanner attempts.
Oversized artifacts are marked failed for that scanner and skipped, so finalization stays bounded
and still reports the remaining scanner results.
The 2,000-resource per-scanner inventory guard is not a fleet-size guarantee: large
tag sets and findings can still exceed the byte budget. Qualify actual artifact sizes
in staging before increasing either limit.

SNS receives a bounded summary with an exact S3 reference. Reports are generated before
notification; their own future delivery outcome lives in `delivery.json`, not the report or manifest.
Standard SNS delivery is at least once. A publish can succeed before acknowledgment is
persisted; run IDs make duplicates recognizable, not impossible.

## Staging and release

See `runbook.md` and `NEXT_STEPS_PLAN.md`. Opt-in deployed tests invoke a named staging
stack and can send reports; they create no discovery fixtures or delete resources:

```bash
export AWS_INTEGRATION_ENABLED=true
export STAGING_ACCOUNT_ID=<approved-account>
export STAGING_REGION=<region>
export STARTER_FUNCTION_NAME=<stack-containing-staging>-StarterFunction
python -m pytest -m staging -o addopts=
```

Linux packaging, deployment and a full scan of demo resources passed on a live staging
stack (2027-01-01, one region). The Bedrock summary, workload-specific pricing and a complete
weekly observation cycle must still be verified before production promotion. Source tests do not
prove AWS permissions, subscriber receipt, real workload classification or realized savings.
The opt-in release gate in `tests/integration/test_release_gate.py` checks three
consecutive full runs after one intentional aborted execution and fresh redrive, plus
one full run in each additional region. It compares inventory with direct AWS API reads.
It requires the same named staging stack in at least two regions of a dedicated account:

```bash
export AWS_RELEASE_GATE_ENABLED=true
export STAGING_ACCOUNT_ID=<dedicated-sandbox-account>
export STAGING_STACK_NAME=<staging-stack-name>
export STAGING_REGIONS=us-east-1,ap-south-1
python -m pytest tests/integration/test_release_gate.py -m staging -o addopts=
```

Freeze sandbox resource changes during this check. A passing result covers those regions
and the observed resources only; see `NEXT_STEPS_PLAN.md` for fault, billing and security
checks that still require separate evidence.
`infra/cost-anomaly-sandbox.yaml` is a separate, account-wide Cost Anomaly Detection
monitor for a sandbox dedicated to this application. Deploy it once with a billing
operator email using a billing/deployment role, then verify alert receipt. It monitors
all services in that account, so it must not be called application-only monitoring in a
shared account. A shared-account rollout needs an activated application cost-allocation
tag or cost category and a management-account monitor configured by the billing owner.
Slack is not a supported direct transport in this release; SNS email is supported.
