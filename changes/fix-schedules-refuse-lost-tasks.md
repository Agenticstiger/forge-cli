### Fixed

- **`fluid generate schedule` for Dagster and Prefect names each task it cannot run.** Both
  engines make ops and tasks of `provider_action` entries only. A `bash`, `python` or `sensor`
  entry of `orchestration.tasks` was left out of the file, and the command exited 0. It now
  exits 1 with the id and the type of each, as it already did for Airflow, and `fluid validate`
  warns about them.
- **Dagster and Prefect files hold no task that does nothing.** For every action but the
  BigQuery ones, so for all of AWS and Snowflake, both engines wrote a task that logged the
  action and returned `True`. A BigQuery query without `params.query` ran `SELECT 1`. Each such
  task is refused now by its id and its action, the command exits 1, and `fluid validate` warns.

### Upgrade notes

- `fluid generate schedule --scheduler dagster` and `--scheduler prefect` now exit 1 for a
  contract with a task they have no code for: a task of another type than `provider_action`,
  every AWS, Snowflake or local action, every action of a contract that names no `provider`,
  and a BigQuery action other than `create_dataset` (with `params.dataset_id`), `query` and
  `run_query` (with `params.query`). The file they wrote before did nothing for these tasks and
  still reported success, so check whether a schedule you rely on ever ran its work. The ways
  on: generate for Airflow (`--scheduler airflow`) if it has an operator for the action, or
  have Dagster or Prefect run `fluid apply --mode amend-and-build --build-id <build>` for the
  build that does the work.
