### Fixed

- **An AWS schedule no longer deploys a Lambda that runs nothing.** For an AWS contract,
  `orchestration.schedule` and `orchestration.triggers` used to become a generated Lambda
  that only logged each task, an EventBridge Scheduler schedule and permissions, under
  IAM roles named in the plan that nothing created. `fluid apply` reported success for a
  schedule that fired and did nothing. Forge deploys nothing on AWS that runs a product's
  builds, so the contract is now refused, with the same `AwsScheduleRunsNoBuildError`
  from `fluid plan`, `fluid generate iac`, `fluid diff` and `fluid apply`. The error names the
  field, the engine as written (or `unset`) and the fix for what it refused. A contract
  with no engine, or with `step-functions`, which the schema does not accept, stops at the
  schema check in `fluid plan` and `fluid apply` first.
- **`fluid plan` no longer passes a schedule `fluid apply` refuses.** A refusal from the
  AWS schedule planner used to end as a warning (`plan_emitter_check_skipped` or
  `schedule_planner_failed`) and the plan was written, while `fluid generate iac` and
  `fluid apply` refused. All three refuse now.
- **The AWS emitters name a planned op that lacks a field.** `lambda.ensure_function`,
  `lambda.add_permission`, `lambda.create_event_source_mapping`,
  `eventbridge.ensure_schedule`, `eventbridge.ensure_rule` and `s3.ensure_notification`
  raised nothing and wrote no resource when a required field was missing. Each now
  refuses with the op and the missing fields. A plan that sets every field emits the same
  module as before.
- **The MWAA refusal no longer points at a schedule that is refused.** Its way out told
  you to set `orchestration.engine` to `none` and keep `orchestration.schedule`. It now
  names a scheduler you run (`fluid generate schedule` writes it for Airflow, Dagster or
  Prefect), or a CI cadence with `fluid apply --mode amend-and-build`.
- **A schedule another engine runs needs no AWS account to plan.** With `dagster`,
  `prefect`, `kubeflow` or `custom`, AWS plans nothing for the schedule, so a plan without a
  resolvable account no longer stops on it.

### Removed

- The generated AWS workflow Lambda, its trigger Lambdas, the Step Functions state
  machine and the `fluid-workflow-execution`, `EventBridgeSchedulerRole` and
  `StepFunctionsExecutionRole` names, and the `schedule_placeholder_lambda` warning.
- `orchestration.triggers` from `examples/contracts/financial_analytics.json`, which
  declares engine `airflow`: nothing on AWS ran it.

### Upgrade notes

- `orchestration.schedule` with `orchestration.engine` set to `none`, or not set, is now
  refused on AWS. Name an engine that runs the product (`dagster` or `prefect`, through
  `fluid generate schedule`), or run `fluid apply --mode amend-and-build` on that cadence
  from CI. For Airflow, `fluid generate schedule --scheduler airflow` writes a DAG for an
  Airflow you run, and the contract is applied without `orchestration.schedule` (see
  `mwaa-environment-not-emitted`).
- `orchestration.triggers` with any engine is now refused on AWS. Run the product from
  your scheduler or from CI on the event, and remove `orchestration.triggers`.
- `orchestration.engine: step-functions` is now refused on AWS, with or without a
  schedule. Use `dagster` or `prefect`, Airflow as above, or a CI cadence.
- The next `fluid apply` of a contract that once got the generated Lambda removes what
  forge made for it: the Lambda functions, the EventBridge Scheduler schedule, the
  permissions, S3 notifications and event source mappings that called them, and the Step
  Functions state machine. None of them holds data, so the data-loss gate does not stop
  for them.
- `orchestration.schedule` with `dagster`, `prefect`, `kubeflow` or `custom` plans no AWS
  schedule resources: that engine's own scheduler runs it. `airflow` and `mwaa` are
  unchanged, and the MWAA environment is still refused by `fluid generate iac`.
- A planned `lambda.ensure_function`, `lambda.add_permission`,
  `lambda.create_event_source_mapping`, `eventbridge.ensure_schedule`,
  `eventbridge.ensure_rule` or `s3.ensure_notification` with a missing required field is
  now refused with the op and the field names instead of being left out of the module.
