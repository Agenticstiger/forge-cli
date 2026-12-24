### Changed

- **forge no longer plans or generates for the Google Cloud project of your credentials.** With no
  project set, `fluid diff`, `fluid export` and the planner behind `fluid apply` used the project
  that the Application Default Credentials belong to, and `fluid generate schedule` wrote it into
  the DAG. OpenTofu does not read it. The project now comes from `--project`, the contract or the
  environment. Where none of them names one, `fluid diff` and `fluid export` stop and say what to
  set.
- `fluid export` takes the project of the contract's exposes on Google Cloud when nothing else
  names one and they agree, as `fluid generate schedule` does.
- The planner and the generators read the variables that OpenTofu reads, in its order:
  `GOOGLE_PROJECT`, `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT`, `CLOUDSDK_CORE_PROJECT`. They read
  `FLUID_PROJECT` after them.

### Fixed

- `fluid policy apply` works for Google Cloud bindings without a project and without credentials.
  It only reports them there.

### Upgrade notes

- If you relied on the project of your credentials, set `GOOGLE_CLOUD_PROJECT` or
  `binding.location.project`. Without one, the module of `fluid generate iac` and `fluid apply`
  leaves out what a trigger adds, such as a Cloud Scheduler job, and a warning says so.
- When several of the variables name different projects, the order above decides now. Before,
  `GOOGLE_CLOUD_PROJECT` came first and `FLUID_PROJECT` second. For `fluid diff` and
  `fluid export`, `FLUID_PROJECT` is also the default of `--project`, which wins over all of them.
- Loading into BigQuery is unchanged: with no project in the binding or in the variables of
  OpenTofu, the client still uses its own default.
