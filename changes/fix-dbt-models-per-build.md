### Fixed

- **`fluid generate transformation` writes a dbt model only for what the build writes.** A dbt build
  with `outputs` got a model, a `schema.yml` entry and tests for every expose of the contract. For
  the expose of another build that was a skeleton, and `dbt build` made a table of one NULL row
  under that expose's name, or failed. When several dbt builds use one folder, a run keeps the
  models of the others and their entries. A `relationships` test on an expose without a model is
  left out, with a warning. A governed BigQuery table that another build writes no longer stops the
  run.
- **`fluid verify --reconcile-dbt` asks a build only for its own models.** For a build without
  `outputs`, beside one that names some, it expected the models of both.

### Upgrade notes

- Generating with `--overwrite` replaces files and deletes none, so a skeleton an earlier version
  wrote for the expose of another build stays in `models/marts/` and dbt still builds it. The
  command names each one, and says when to delete it.
- When several dbt builds use one folder, generate each of them: one run no longer writes skeletons
  for the others.
- `outputs` that name no expose of the contract, such as a table name, now count as none: the build is
  taken to write each expose that no other build names. So `fluid validate` checks such a dbt build
  against them, and can refuse it for its platform or a column type. Write the `exposeId`s into
  `outputs`, and the platform into `execution.runtime.platform`.
