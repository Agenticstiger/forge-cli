### Fixed

- **`fluid verify --strict` fails when the last run of an acquisition build failed.** The probe
  was printed in red and the run exited 0. It now exits 1 when the last run failed or was
  cancelled, or passed its dead-letter limit or its row budget, and when the probes did not run.
  `--warn-only` downgrades it to a warning under `--strict`. A run that succeeded with no new rows, a build not
  applied yet, and a run record of another machine still only show.

### Upgrade notes

- A pipeline whose `fluid verify --strict` passed over a failed acquisition run now stops there.
  Run the build again, or pass `--warn-only` (`VERIFY_STRICT=false` in a generated pipeline).
