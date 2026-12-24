### Fixed

- **`fluid verify --strict` fails when the last run of an acquisition build failed.** The probe
  was printed in red and the run exited 0. It now exits 1 when the last run failed or was
  cancelled, or passed its dead-letter limit or its row budget, and when the probes did not run.
  `--warn-only` downgrades it to a warning under `--strict`. A run that succeeded with no new rows, a build not
  applied yet, and a run record of another machine still only show.
- **`fluid verify` reports a Databricks table that `fluid apply` refuses as an error.** It said
  "no verifier" and skipped the expose, so with a second, healthy expose `--strict` exited 0 on
  a contract that `fluid apply` and `fluid generate iac` refuse. The error names the kind of the
  refusal, and the run exits 1 with or without `--strict`, as `fluid diff` does.
- **`fluid verify` decides for each expose whether a pipeline outside forge-cli writes it.** One
  reference build excused a missing or empty table on every expose, and a contract with no build
  was held to tables it does not write. An expose that no build writes, or that reference builds
  alone write, is reference-only: a missing table is an INFO line and an empty one is not gated.
  Every other expose is held to its table, whatever the other builds are.
- **A check that could not look is no longer taken for a table not built yet.** On a
  reference-only expose a failed login, a BigQuery table that cannot be read, an unset variable, a
  missing path and a failed Iceberg publish were an INFO line, and the run could exit 0. Each is
  an error now. Snowflake answers alike for a table that is not there and one the role has no
  privilege on, and the line says so.

### Upgrade notes

- A pipeline whose `fluid verify --strict` passed over a failed acquisition run now stops there.
  Run the build again, or pass `--warn-only` (`VERIFY_STRICT=false` in a generated pipeline).
- A contract with forge-cli builds and reference builds that name no `outputs` is held to every
  table, because each build may write each expose. So is every table no build names, when a
  forge-cli build has an empty `outputs` or names an expose that is not there. Name the
  `outputs` of each build.
- A contract with no builds whose tables `fluid apply` creates itself reports a missing table as
  INFO. `--strict` still fails when nothing was verified; pass `--require-every-port` to require
  every table.
