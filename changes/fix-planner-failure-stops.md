### Fixed

- **A Snowflake table whose name needs quotes no longer costs the contract its tasks.** With a
  table such as `LOAN-EVENTS` that a SQL build writes, the module was built without the tasks of
  `orchestration.tasks`, and `fluid generate iac` and `fluid apply` ended with exit 0.
- **A GCP or Snowflake contract that cannot be planned stops `fluid plan`, `fluid apply` and
  `fluid generate iac`,** as an AWS one does, and `fluid validate` reports it. Before, the module
  was built without what the planner adds. A provider that is not installed, or a GCP one without
  a project, still leaves the plan out, as before.
- **`platform: bigquery`, `gcs` and `google` are planned as GCP,** so the module can gain what the
  GCP planner adds, and the planner's sovereignty check runs. The contract schema takes `gcp` only,
  so this concerns `fluid generate iac` on a contract that `fluid validate` refuses.

### Upgrade notes

- **A task that was left out is created by the next `fluid apply`, and it starts by itself:** it
  runs on its schedule, or after the task it follows, and each run costs compute. `fluid plan` and
  `fluid apply` name each such task. Two cases stay silent: `fluid plan` cannot name a task while a
  variable it needs is not set, and `fluid generate iac` prints no such note, so read
  `tofu plan` there. Set `enabled: false` on the task to create it suspended.
- A GCP or Snowflake contract that ended with exit 0 although its planner had failed now ends with
  exit 1. The error names the product; run `fluid validate`.
