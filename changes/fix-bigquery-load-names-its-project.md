### Changed

- **A DuckDB or inline SQL build does not load into BigQuery when nothing names the project.** With
  no project in the binding or in `GOOGLE_PROJECT`, `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT` or
  `CLOUDSDK_CORE_PROJECT`, the client took the project that the credentials belong to. The build now
  stops before it reads its source and says what to set. This holds with `BIGQUERY_EMULATOR_HOST` too. `fluid verify`, which
  only reads, is unchanged.
- **dbt builds in the project that OpenTofu creates the tables in.** The dbt profile that forge
  writes for BigQuery takes the build's `execution.runtime.resources.project`, then the project
  that OpenTofu creates the build's BigQuery tables in, which their bindings name or the variables
  that OpenTofu reads. When the tables are in several projects, or there is none, it takes those
  variables, then `FLUID_PROJECT` and `GCP_PROJECT`. Before, it did not read the bindings, and
  `GCP_PROJECT` came first with only `GOOGLE_CLOUD_PROJECT` after it, so the two could name
  different projects. With no project at all, the build stops and says what to set; before, dbt got
  an empty project.

### Upgrade notes

- If your loads relied on the project of your credentials, set `GOOGLE_CLOUD_PROJECT` or
  `binding.location.project`.
- dbt can build in another project than before when the bindings name one, when `GOOGLE_PROJECT` and
  `GOOGLE_CLOUD_PROJECT` differ, or when `GCP_PROJECT` differs from one of the other variables. To
  choose it yourself, set `execution.runtime.resources.project`.
- In the `sources.yml` that forge writes, a dbt source whose upstream contract forge cannot find is
  still read from `GCP_PROJECT` when it is set. If that is another project than the source's, set
  `FLUID_SOURCE_DATABASE` or unset `GCP_PROJECT`.
- `fluid apply --dry-run` with a build also stops when nothing names the project, for a dbt build
  and for a build from inline SQL.
