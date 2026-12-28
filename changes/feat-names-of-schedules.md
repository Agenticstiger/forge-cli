### Fixed

- **A contract whose id starts with a digit keeps it in the names of its schedule.** `1orders`
  took the file name and the Airflow DAG id of the contract `orders`. Both are `task_1orders` now,
  as its Dagster job and its Prefect flow are called already, and so is the DAG of
  `fluid scaffold-composer`. A `--dag-id` that starts with a digit keeps it in the same way.
- **Two contracts no longer replace each other's schedule in one folder.** `gold.garden` and
  `gold-garden` have the same file name, and so have two contracts with a scheduled build of the
  same id. `fluid generate schedule --overwrite` left the schedule of the second one alone in the
  folder, with exit code 0. It now exits 1, names both contracts and changes nothing.
  `fluid export`, and `fluid generate-airflow` and `fluid scaffold-composer` without `--force`, do
  the same. They also refuse a DAG that has the DAG id of another contract's in the folder.

### Upgrade notes

- **An id that starts with a digit: delete the old file when you make the schedule again.**
  `1orders` moves from `orders_dag.py` to `task_1orders_dag.py`, and with
  `fluid scaffold-composer` from `orders.py` to `task_1orders.py`. With both files in the folder
  Airflow runs the tasks twice. The new DAG starts without the history of the old one.
  `fluid export` keeps `1orders_dag.py`. For a contract with scheduled builds,
  `fluid generate schedule` refuses such an id, as before: rename the contract.
- **Two contracts that got the same name now stop the second command**, and the message says what
  helps: another folder, another id for one of the two contracts or builds, or
  `fluid generate schedule --dag-id`. If you renamed a contract, delete the file it had under its
  old id.
- `fluid export` no longer replaces a file that does not say it was generated for the same contract,
  such as one written by hand. Move the file, or export to another folder.
- A DAG that an earlier release of `fluid scaffold-composer` wrote does not say which contract it
  is for. It is replaced as before.

### Known issues

- The Airflow DAG of the tasks of `orchestration` has the same DAG id in every environment. To keep
  two in one Airflow, give each its own:
  `fluid generate schedule <contract> --scheduler airflow --env dev --dag-id orders_dev --overwrite`.
  The DAGs of scheduled builds have the environment in their id already.
