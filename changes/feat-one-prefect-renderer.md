### Added

- **Prefect flows for AWS, GCP and Snowflake that do their work.** `fluid generate schedule
  --scheduler prefect` and `fluid export --engine prefect` now write the same flow, for Prefect
  3.2 or later. It runs the operations the Dagster job runs, checks the result of each, and also
  runs `aws.redshift.execute_sql` (with `params.sql`, `params.cluster` and `params.database`),
  whose statement it follows until it ends. Connect to a Prefect server and run the file with
  `python <file>`: it serves the flow on the contract's schedule and timezone.

### Fixed

- **A generated Prefect flow loads in Prefect 3.** Every file both commands wrote before imports
  `prefect.deployments.Deployment`, which Prefect 3 does not have, so none of them started.
- **A Prefect flow keeps the order of its tasks, and fails when one of them fails.** A task that
  waits for a failed one does not start; the others run to their end. On GCP and Snowflake the
  order that `dependsOn` gives was lost, and on AWS a query or a function that failed was
  reported as done.
- **`fluid export --engine prefect` refuses what it cannot run.** It left out every task that is
  not a `provider_action`, and picked its AWS code by the service alone. Each task it has no code
  for is now refused by its id and its action.
- **A failed Snowflake task no longer prints its SQL into the run log.** In Dagster jobs and
  Prefect flows the statement was part of the failing line, which both tools log.

### Removed

- `generate_prefect_flow` can no longer be imported from `fluid_build.providers.aws.codegen`,
  `fluid_build.providers.gcp.codegen` or `fluid_build.providers.snowflake.codegen`. Use
  `fluid export --engine prefect`.

### Upgrade notes

- Make every generated Prefect file again: `fluid generate schedule <contract> --scheduler prefect
  --overwrite`, or `fluid export <contract> --engine prefect`. A file made before does not load
  in Prefect 3. In Prefect 2 it repeats a query that failed, also one that had written rows before
  it failed. The new file repeats only what makes a dataset, a bucket, a database or a topic.
- A Snowflake flow reads its user and password from two Prefect `Secret` blocks,
  `snowflake-user` and `snowflake-password`. The file says how to make them. The account is always
  yours, never the contract's: the command takes it from your own environment
  (`SNOWFLAKE_ACCOUNT`) and writes it into the file. To run the flow against another account, make
  the file again.
- `schedule: daily`, `weekly` and `monthly` in an exported AWS flow mean midnight, as everywhere
  else. The file said 02:00.
- An `aws.redshift.execute_sql` task needs `params.database`. The file filled in `dev`.
- The deployment is named after the contract's id, with `--env` as `<contract id>__<env>`. A
  deployment that an earlier file made stays in Prefect until you delete it.
- Make a generated Dagster job for Snowflake again, so that a failure no longer logs the SQL.
- Both commands ask for the GCP project, the AWS region, and the Snowflake account, database and
  warehouse when nobody named them, and for a GCP region when a task makes a dataset or a bucket
  without `params.location`.
