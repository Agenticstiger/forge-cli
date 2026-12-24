### Fixed

- **`fluid scaffold-composer` and `fluid generate-airflow` leave a DAG file that forge did not
  write.** Both replaced a file at the DAG's name without a word, such as a hand-written DAG in
  a shared folder. They now stop with exit code 1, name the file and change nothing. A DAG that
  forge wrote, in this release or an earlier one, is still written again.
- **`fluid scaffold-composer` runs the DAG when the contract says.** It read
  `execution.trigger.cron` only, so a contract with `schedule` ran at 02:00. It now reads
  `schedule` first, then `cron`, with the presets (`@hourly`), the names of days and the
  `timezone`. `orchestration.schedule` and `orchestration.timezone` count when no build names a
  schedule, or when that section has a schedule and declares the tasks.

### Added

- `--force` on `fluid scaffold-composer` and `fluid generate-airflow` replaces a file that forge
  did not write.

### Changed

- `fluid scaffold-composer` writes one DAG, so it refuses builds that run on different schedules,
  where it took the first one, and a build that runs when a dataset updates. `fluid generate
  schedule` writes a DAG for each. It also refuses a schedule or a timezone that
  `fluid generate schedule` refuses, such as `daily` without the `@`. That includes a cron with
  six fields and Quartz's own day forms (`15W`, `L-3`, `5L`), which it wrote before: Airflow
  reads the seconds in another place, or does not load the DAG. The last Friday of a month as
  Airflow writes it, `0 3 * * L5`, still works here.

### Upgrade notes

- A script that runs `fluid scaffold-composer` or `fluid generate-airflow` over a file forge did
  not write now fails. Move the file, or add `--force`.
- Run `fluid scaffold-composer` again for a contract that uses `schedule`, `timezone` or
  `orchestration.schedule`: the DAG written before runs at another time than the contract says.
