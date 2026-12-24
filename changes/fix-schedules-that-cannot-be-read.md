### Changed

- **`orchestration.schedule: manual` (or `none`) means no schedule** for the tasks of the section.
  Airflow gets `schedule=None`, Dagster a job without a `ScheduleDefinition`, and Prefect a flow
  that is served without one. Such a contract ran every night before.

### Fixed

- **A schedule that cannot be read stops the command.** `fluid generate schedule` and
  `fluid export` wrote a run every night for `fortnightly`, `every day at 3`, `rate(1 day)` or a
  cron with a field missing, and put any text of five words into the file as a cron.
  `fluid scaffold-composer` did the first of the two. They now exit 1, name the value and write no
  file. `fluid validate` warns, and `fluid validate --strict` refuses. `fluid generate iac` refuses
  it too for a DAG that it deploys to Cloud Composer.
- **`orchestration.dagConfig.schedule` counts for Airflow** and for `fluid scaffold-composer`.
  Dagster and Prefect read it already. The Airflow DAG ran at 02:00.
- **A timezone that does not exist stops the command.** `timezone: Zurich` went into the file, and
  the scheduler could not load it.
- `@midnight` means 00:00 in Dagster and Prefect too. It ran at 02:00 there.
- The Dagster and Prefect files of an ingest build (`.fluid/artifacts/<id>/schedule/`) run
  `fluid apply --mode amend-and-build --build-id <id>`. They passed `--build`, which `fluid apply`
  refuses, so every run failed.
- When `fluid generate schedule`, `fluid export` or `fluid validate` refuses a task, its id is shown
  on one line, with characters that are not printable spelled out.

### Upgrade notes

- **`schedule: manual` or `none`: the tasks ran every night until now.** Make the file again and
  they run only when somebody starts them. If you relied on the nightly run, write a cron.
- **An Airflow DAG with `orchestration.dagConfig.schedule` ran at 02:00.** Make the file again and
  it runs when that schedule says. In `fluid scaffold-composer` that schedule now also comes before
  the trigger of a build, when the section has tasks.
- `@midnight` in Dagster and Prefect moves from 02:00 to 00:00 when you make the file again.
- A schedule or a timezone that cannot be read now fails. Write a cron with five fields
  (`0 3 * * 1`), one of `hourly`, `daily`, `midnight`, `weekly`, `monthly` and `yearly`, with or
  without `@`, or `manual`. `@once` works for Airflow only. A cron with six fields, or one in the
  form of AWS (`cron(...)`), is refused. A timezone is an IANA name such as `Europe/Zurich`.
- A section with tasks and no schedule still runs every night at 02:00 in its timezone. The commands
  now say so on stderr.
