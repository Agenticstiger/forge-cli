### Fixed

- **A contract whose id starts with a digit keeps it in the names of its schedule.** `1orders`
  took the file name and the Airflow DAG id of the contract `orders`. Both are `task_1orders` now,
  as its Dagster job and its Prefect flow are called already, and so is the DAG of
  `fluid scaffold-composer`. A `--dag-id` that starts with a digit keeps it in the same way.

### Upgrade notes

- **An id that starts with a digit: delete the old file when you make the schedule again.**
  `1orders` moves from `orders_dag.py` to `task_1orders_dag.py`. With both files in the folder
  Airflow runs the tasks twice. The new DAG starts without the history of the old one.
