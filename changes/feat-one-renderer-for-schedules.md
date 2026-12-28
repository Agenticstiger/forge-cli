### Added

- **Dagster jobs for AWS and Snowflake that do their work.** `fluid generate schedule
  --scheduler dagster` and `fluid export --engine dagster` now write the same file, through one
  renderer. It runs these operations and checks the result of each, so a query or a function
  that fails also fails its op:
  - AWS: `s3.create_bucket`, `s3.ensure_bucket`, `glue.create_database`,
    `glue.ensure_database`, `athena.query`, `athena.run_query` and `athena.execute_query` (with
    `params.output_location`), and `lambda.invoke`;
  - GCP: `bigquery.create_dataset`, `bigquery.query`, `bigquery.run_query`, `create_bucket` and
    `ensure_bucket` of `gcs` or `storage`, and `pubsub.create_topic`;
  - Snowflake: `query`, `run_query`, `execute_sql`, `execute` and `run` of `sql`, `query` or
    `snowflake`, with their SQL.

### Fixed

- **`fluid generate schedule` reads the cloud of `orchestration.tasks` from the bindings.** The
  Airflow, Dagster and Prefect engines read a top-level `provider`, which no contract schema
  has, so every `provider_action` task of a contract that `fluid validate` accepts was refused.
  The cloud, project and region now come from `exposes[].binding`, with `{{ env.X }}` read from
  the environment. A `provider` that is written still wins. Exposes bound to two clouds,
  projects or regions are refused by name, and `fluid validate` warns.
- **`fluid export` reads the same bindings.** Without `--provider` it took every contract for
  AWS. The region was always `europe-west3` unless you passed `--region` or set `FLUID_REGION`,
  for AWS too, which has no such region.
- **A build with no trigger is asked for one.** `fluid generate schedule` names each build of a
  contract that says nothing about when it runs, instead of refusing an action the author never
  wrote.
- **`fluid export --engine dagster` refuses what it cannot run.** It left out every task that is
  not a `provider_action`, and picked its AWS code by the service alone: `aws.glue.run_job`
  created a database, or did nothing, and reported success. A failed Athena query or Lambda
  function passed. Each task it has no code for is now refused by its id and its action.
- **`fluid export --engine dagster` on AWS keeps the schedule's timezone.** The job ran in UTC
  whatever `orchestration.timezone` says.
- **A Lambda function that runs for minutes is waited for.** The client of the Dagster job gave
  up after one minute and called the function again.
- **A Dagster job keeps the schedule of `orchestration.dagConfig`.** On AWS and GCP it was not
  read, and the job ran every night at 02:00.
- **A contract id no longer breaks its Dagster job.** On GCP and Snowflake an id such as
  `ScheduleDefinition` took the name of something the file still needs.

### Upgrade notes

- `fluid export --engine dagster` now exits 1 for a contract with a task it has no code for,
  where it wrote a file without that task, or with an op that did nothing. Remove the task, or
  generate for Airflow (`--engine airflow`) if it has an operator for the action.
- Some names that `fluid export --engine dagster` did run are refused, because the code went by
  the service: write an AWS action as one of the operations above (`s3.create` is
  `s3.create_bucket`), a Snowflake one in three parts with one of the services listed
  (`snowflake.sql.query`, not `snowflake.query` or `snowflake.table.query`), and a GCP one that
  begins with `gcp.` and has three parts.
- A dataset or a bucket that a Dagster job makes on GCP is in the region of the job, not in `US`.
  Set `params.location: US` to keep the old place.
- `fluid export` runs on the project, region, Snowflake database and warehouse of the bindings
  before those of the environment, `FLUID_PROJECT` and `FLUID_REGION` included. For a contract
  that writes a top-level `provider`, the environment still comes first. Pass `--project` (on
  Snowflake, the database) and `--region` to choose others. In the environment, `AWS_REGION` and
  `AWS_DEFAULT_REGION` now come before `FLUID_REGION`, and `SNOWFLAKE_DATABASE` and the project
  variables that OpenTofu reads, such as `GOOGLE_CLOUD_PROJECT`, before `FLUID_PROJECT`, as in
  `fluid generate schedule`.
- `fluid export --engine dagster` asks for an AWS region and a Snowflake warehouse that nobody
  named, and for a GCP region when a task makes a dataset or a bucket without
  `params.location`. It filled in `europe-west3` and `COMPUTE_WH`. An Airflow export on AWS
  runs in `us-east-1` when neither the bindings nor the environment name a region.
- `fluid generate schedule --scheduler dagster` needs the GCP project, the AWS region, a GCP
  region when a task makes a dataset or a bucket without `params.location`, and the Snowflake
  account, database and warehouse, and asks for one that is missing. The account is always
  yours, from `SNOWFLAKE_ACCOUNT`, because the job logs in with your user and password: a
  contract bound to another account is refused, and so is an account from the project's own
  `.env` file.
- `fluid validate --format json` and `--format sarif` give the warning about a root
  `providerActions` the code `ERR_CONTRACT_UNSCHEDULED_PROVIDER_ACTION`. It was
  `ERR_CONTRACT_UNRENDERED_ORCHESTRATION_TASK`, which stays for the entries of
  `orchestration.tasks`.
