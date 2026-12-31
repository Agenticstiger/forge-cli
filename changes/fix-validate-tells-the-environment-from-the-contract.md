### Fixed

- **`fluid validate` no longer calls a contract invalid for what the machine lacks.** An
  unset `DATABRICKS_WAREHOUSE_ID`, a run-as account that the operator has not listed and a
  dbt `repository` whose folder is not there are now warnings, with codes of their own in
  `--format json`. `fluid plan`, `fluid apply` and `fluid generate iac` refuse them as before.
  A service that holds only the text of a contract can also check it with `--spec-only`, which
  asks nothing but the rules of FLUID.

### Upgrade notes

- A mistyped `repository` now passes a plain `fluid validate` with a warning. `--strict`,
  `fluid plan` and `fluid apply` still stop.
