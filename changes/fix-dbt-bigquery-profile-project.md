### Fixed

- **The `profiles.yml` of a generated dbt project names the BigQuery project that its tables are
  in.** It read `GCP_PROJECT` only. So dbt stopped when only `GOOGLE_CLOUD_PROJECT` or the binding
  named the project, and built in another project than OpenTofu when `GCP_PROJECT` named one. The
  file now chooses as `fluid apply` does: the build's `execution.runtime.resources.project`, then
  the project of its tables, then `GOOGLE_PROJECT`, `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT`,
  `CLOUDSDK_CORE_PROJECT`, `FLUID_PROJECT` and `GCP_PROJECT`. A dbt that forge runs in a container
  gets all of these variables.
- With such a file, `fluid apply` hands dbt the project of the contract that it applies, in
  `FLUID_DBT_PROJECT`. So `--env prod` builds in the project of the overlay, although the file was
  generated for another one. When the tables are in several projects and nothing else names one, the
  build stops and says what to set.

### Upgrade notes

- `fluid apply` uses the `profiles.yml` that is in a dbt project, so a project generated before
  still reads `GCP_PROJECT` only. Generate it again with `fluid generate transformation
  --overwrite`, after you save your own changes. Then dbt can build in another project than before:
  the one that the build, the bindings or one of the other variables name.
- When you or a scheduler start dbt without forge, the file uses the project of the contract as it
  was generated. For another environment set `FLUID_DBT_PROJECT`. `fluid apply` gives dbt that
  variable itself where the contract or the environment names the project, so to choose another
  one there, set `execution.runtime.resources.project`.
