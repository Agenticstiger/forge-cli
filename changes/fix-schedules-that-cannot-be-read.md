### Changed

- **`orchestration.schedule: manual` (or `none`) means no schedule.** Airflow gets
  `schedule=None`, Dagster a job without a `ScheduleDefinition`, and Prefect a flow that is served
  without one. Such a contract ran every night before.
- `@midnight` means 00:00 in Dagster and Prefect too. It ran at 02:00 there.

### Fixed

- **A schedule that cannot be read stops the command.** `fluid generate schedule`,
  `fluid export` and `fluid scaffold-composer` wrote a run every night for `fortnightly`,
  `every day at 3`, `rate(1 day)` or a cron with a field missing, and put any text of five words
  into the file as a cron. They now exit 1, name the value and write no file. `fluid validate`
  warns, and `fluid validate --strict` refuses.
- **`orchestration.dagConfig.schedule` counts for Airflow.** Dagster and Prefect read it already.
  The Airflow DAG ran at 02:00.
- **A timezone that does not exist stops the command.** `timezone: Zurich` went into the file, and
  the scheduler could not load it.
- The Dagster and Prefect files of an ingest build (`.fluid/artifacts/<id>/schedule/`) run
  `fluid apply --mode amend-and-build --build-id <id>`. They passed `--build`, which `fluid apply`
  refuses, so every run failed.
- The messages about a task show its id on one line, with characters that are not printable
  spelled out.

### Upgrade notes

- **`schedule: manual` or `none`: the tasks ran every night until now.** Make the file again and
  they run only when somebody starts them. If you relied on the nightly run, write a cron.
- A contract whose schedule or timezone cannot be read fails in the three commands above. Write a
  cron with five fields (`0 3 * * 1`), one of `hourly`, `daily`, `midnight`, `weekly`, `monthly`
  and `yearly`, with or without `@`, or `manual`. `@once` works for Airflow only. A cron with six
  fields, or one in the form of AWS (`cron(...)`), is refused.
- A section with tasks and no schedule still runs every night at 02:00 in its timezone. The two
  commands now say so on stderr.
