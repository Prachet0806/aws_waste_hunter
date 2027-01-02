# Remediation implementation and release evidence

## Live AWS staging test (2027-01-01)

**Passed, except the Bedrock AI summary.** Fresh `waste-hunter-staging` stack in ap-south-1,
built in the Linux SAM container from `ddcfc32`, with demo waste from
`scripts/seed_demo_waste.sh`. All three runs finished `ok`.

| Run | Result |
| --- | --- |
| Smoke test, 2 scanners, empty region | 0 findings, 11 s |
| Full scan, 7 scanners | 3 findings, all priced, $4.47/month, 16 s |
| Full scan, one volume suppressed by tag | 2 findings, 1 suppressed, $4.38/month, 7 s |

| Area | Live result |
| --- | --- |
| Build, deployment, Starter and workflow | Passed |
| Discovery | All 7 scanners completed. Only EBS and EIP had something to flag; there were no load balancers or RDS |
| Live pricing | Passed for gp3 volumes and an idle public IPv4 address |
| Ranking, action plans, tag compliance, suppression | Passed |
| S3 report and SNS report email | Passed; email received |
| CloudTrail creator | 2 of 3 found. The miss, a disk made by a server launch, is fixed in source and resolved correctly when run locally against the same account. The fix is not deployed yet |
| Bedrock AI summary | **Blocked.** The account is not authorized for Claude or Amazon Nova. The fallback worked: the template email went out |
| Demo teardown | Passed; no demo resources left |

Not covered: updating an existing stack (the pre-traffic hook calls Bedrock, so updates roll
back until access is granted), idle EC2/RDS and old-snapshot findings (they need 7 days of
history), other regions, production, and the opt-in release gate. `SummaryFallbackAlarm` fired as
it should, but the health topic has no subscriber, so nobody was notified; no other alarm was tested.

## Implemented

- **Discovery:** per-operation failures, run-level completeness, and incomplete metrics never
  reported as idle.
- **Cost:** live catalog prices with SKU, rate and time recorded; failed lookups stay unpriced.
- **Orchestration:** isolated scanner tasks, retries, conditional DynamoDB leases, write-once S3
  artifacts, stable SNS run IDs, and redrive with a new key.
- **Security and operations:** a separate role per function, encryption, retention, alarms, a
  dashboard and a runbook.
- **Checks (2027-01-01):** 451 tests passed and 2 opt-in AWS tests skipped, 86.6% coverage
  (80% required). Hosted CI on `main` passed, including cfn-lint, pip-audit, the Linux SAM
  build and the artifact import check.

## Required AWS release checklist (unchecked items are pending)

Done on staging, 2027-01-01:

- [x] Linux Python 3.12 SAM container build and artifact import smoke test.
- [x] Deploy an approved staging account/region with separate destinations.
- [x] Confirm the SNS report subscription and actual receipt of the email.
- [x] Verify least-privilege discovery, pricing, report-prefix, table and KMS access. The deployed
      policies were reviewed. IAM simulation allowed the sampled reads and denied the sampled
      delete, stop and tag actions. The bucket is encrypted and blocks public access; the table
      uses KMS.

Pending:

- [ ] Update the existing staging stack in `SummaryMode=deterministic` through the deployment role and the pre-traffic hook.
- [ ] Get Bedrock model access, then verify the AI summary in `SummaryMode=bedrock`.
- [ ] Subscribe to the SNS health topic and confirm receipt.
- [ ] Verify deployment-role separation (bootstrap stack).
- [ ] Confirm incomplete metrics cannot create idle findings; validate CloudWatch dimensions.
- [ ] Verify protected/shared snapshots and failed AMI discovery suppress recommendations.
- [ ] Verify active Multi-Attach volumes and Aurora members do not overlap financially.
- [ ] Review actual pricing SKUs/configurations and unpriced disclosures (gp3 and public IPv4 done),
      and compare with Cost Explorer or CUR for the same period.
- [ ] Exercise scanner timeout, denied discovery, report rendering, SNS and S3 failure cases.
- [ ] Verify every finding survives beyond 500 rows and manifest status matches the execution.
- [ ] Exercise duplicate events and stage/publish acknowledgment retry cases.
- [ ] Test fleet size limits, API throttling, memory and finalization headroom.
- [ ] Exercise operational alarms, missing completion and maintenance suppression
      (`SummaryFallbackAlarm` fired; the rest are untested).
- [ ] Deploy the cost anomaly template once in a dedicated account and verify receipt. Shared
      accounts need billing-owned application allocation.
- [ ] Pass the release gate: three consecutive full scans, including the recovery run, and at least
      two regions, all checked against direct AWS inventory. Local tests cannot replace this.
      The sandbox account is shared, so this proves correct results for a stable inventory, not
      account isolation. Seed only gp3 and EIP waste: an unpriced finding fails the gate.
- [ ] Observe a weekly cycle and compare results with independent resource review.
- [ ] Approve production cutover and retain rollback artifacts/evidence.

## Explicit limitations

- **Scope:** one stack scans one account and region. Tag compliance covers only the resources the
  scanners discover, not every AWS service.
- **Pricing:** Aurora, Multi-AZ and unsupported platforms stay unpriced unless a rate is configured.
  Snapshot cost is unknown without billed storage data. Commitments, discounts and realized
  savings are not calculated. `pricing_verified` means catalog evidence, not billing evidence.
- **Creator lookup:** only the free 90-day CloudTrail history. A disk made by a server launch and
  later detached shows `not found`.
- **Feedback:** there is no way to record whether a recommendation was accepted or what it saved.
- **Delivery:** SNS is at least once, so duplicates are possible, and a successful publish does not
  prove anyone received the email. Slack is not supported.
- **Local runner:** it cannot cancel blocked work. Production uses hard Lambda timeouts.
- **Repeated discovery calls:** isolated scanners may call the same API. Any optimization must keep
  their independent completeness and failure boundaries.
