### Fixed

- **A product with nothing to schedule any more loses the DAGs forge deployed for it.** When a
  contract's last scheduled build became continuous, manual or a Flink job, stage 11 of
  `fluid ship` was skipped, and the DAG of an earlier run stayed in the scheduler and kept
  starting runs. Stage 11 now retires it. Only files that carry forge's own mark for that
  product and `--env` go; a hand-written file in the same folder stays. A copy of forge's DAG
  that you edited and that still carries the mark counts as forge's.

### Added

- `fluid schedule-sync --nothing-scheduled <product-id>` pushes nothing and retires the DAGs of
  that product and `--env`. `fluid ship` passes it. It deletes on a local path and on
  `git+ssh://`, where forge can read the files. For S3, GCS, SSH, Azure, MWAA, Composer and
  Astronomer it prints the folder and how to know the files. `--delete-scope none` deletes
  nothing, and on a local path names the DAGs that stay.

### Changed

- For a contract with nothing to schedule, stage 11 of `fluid ship` runs where it was skipped,
  when `SCHEDULER` is an Airflow one and stage 3 has run. With a `git+ssh://` destination it
  clones the repository, so it needs access to it. With `SCHEDULER=airflow` and a blank
  `SCHEDULER_DESTINATION` it is still skipped.
- `orchestration.engine: none` takes the schedule out of forge's hands, so stage 11 deletes no
  DAG then. On a local path it names each one of forge's that stays and still runs; elsewhere
  it is skipped, and removing them is yours to do.

### Upgrade notes

- On a local path or `git+ssh://`, the first `fluid ship` with stage 11 after this upgrade
  deletes the DAGs of earlier runs for a product that schedules nothing now. DAGs made from hand-declared
  `orchestration.tasks` carry no such mark: remove them by hand.
