### Fixed

- **`fluid generate schedule` for Dagster and Prefect names each task it cannot run.** Both
  engines make ops and tasks of `provider_action` entries only. A `bash`, `python` or `sensor`
  entry of `orchestration.tasks` was left out of the file, and the command exited 0. It now
  exits 1 with the id and the type of each, as it already did for Airflow, and `fluid validate`
  warns about them.

### Upgrade notes

- `fluid generate schedule --scheduler dagster` and `--scheduler prefect` now exit 1 for a
  contract whose `orchestration.tasks` hold another type than `provider_action`. Remove those
  tasks, or run them outside the generated file.
