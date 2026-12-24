### Fixed

- **`fluid generate schedule` for Dagster and Prefect names each task it cannot run.** Both
  engines make ops and tasks of `provider_action` entries only. A `bash`, `python` or `sensor`
  entry of `orchestration.tasks` was left out of the file, and the command exited 0. It now
  exits 1 with the id and the type of each, as it already did for Airflow.
- **Dagster and Prefect files hold no task that does nothing.** Both engines have code for
  three BigQuery operations: `create_dataset`, `query` and `run_query`. For every other action,
  so for all of AWS and Snowflake, they wrote a task that logged the action and returned
  `True`. A BigQuery query without `params.query` ran `SELECT 1`, and a dataset without
  `params.dataset_id` was created as `unknown_dataset`. Each such task is refused now by its id
  and its action, and the command exits 1.
- **A Dagster or Prefect file is no longer empty beside builds.** For an `orchestration`
  section that names no tasks, both engines wrote a file with nothing in it, and the command
  exited 0. It now exits 1 and names each build that would not run.
- **`fluid validate` warns about all three** when `orchestration.engine` is `dagster` or
  `prefect` and the tasks are written in the contract.
- **A dbt build is no longer scheduled as a query without SQL.** For a contract with `builds`
  and no `orchestration` section, `fluid generate schedule` gave a build with `engine: dbt` an
  SQL action. It is a dbt action now, and each engine refuses it by name. For Airflow the
  message says what runs a dbt build on a schedule.
- **`fluid generate schedule` names the `providerActions` it does not schedule.** A contract
  that schedules nothing else ended with "Orchestration has no tasks" or "No build needs a
  DAG", or gave an empty Dagster or Prefect file. The command now names each action, says that
  forge does not schedule provider actions, and exits 1. `fluid validate` warns the same when
  the contract has an `orchestration` section; without one it asks for no schedule. When tasks
  or builds are scheduled, the command notes that the actions are not in the schedule.

### Upgrade notes

- `fluid generate schedule` for Dagster and Prefect now exits 1 for a contract with a task they
  have no code for:
  - a task of another type than `provider_action`;
  - every action that is not one of the three BigQuery operations with its parameter, on any
    provider, and every action of a contract that names no `provider`;
  - the tasks the command makes itself from `builds` when there is no `orchestration` section,
    for the same actions. That covers builds on AWS, Snowflake and local, and on GCP every build
    but an SQL one that carries its SQL. A cron trigger on the build changes nothing for these
    two engines.

  The files they wrote before logged these tasks and reported success, so check whether a
  schedule you rely on ever ran its work. The ways on: generate for Airflow
  (`--scheduler airflow`) if it has an operator for the action, or have Dagster or Prefect run
  `fluid apply --mode amend-and-build --build-id <build>` for the build that does the work.
- A build with `engine: dbt` that carries `properties.sql` or `properties.query` did run, as a
  plain query, on BigQuery and in the Airflow DAG of a contract with no `orchestration` section
  and no triggered build. It is refused now. Give the build a cron trigger
  (`execution.trigger`) and generate for Airflow: its DAG runs `fluid apply` for it.
- `fluid generate schedule` and `fluid generate-airflow` now exit 1 for a contract that has
  `providerActions` and schedules nothing else, also beside builds that get no DAG (manual,
  event or continuous ones), where they exited 0 with "No build needs a DAG". Write the work as
  `orchestration.tasks`; the rules above hold for those tasks too.
- Both engines also exit 1 for an `orchestration` section that names no tasks beside builds.
  Give each build a cron trigger and generate for Airflow, or have Dagster or Prefect run
  `fluid apply --mode amend-and-build --build-id <build>` for each.
- Two more commands stop for these contracts. `fluid generate artifacts` fails when it writes
  the schedule, and `fluid validate --strict` counts the new warnings as failures. Take one of
  the ways above, or, if your own scheduler runs the work, set `orchestration.engine: none`:
  neither command then asks for a schedule.
