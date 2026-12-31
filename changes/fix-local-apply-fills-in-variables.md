### Fixed

- **A plain local `fluid apply` fills in `{{ env.NAME }}` in the SQL of a build,** as
  `--mode amend-and-build` does. It wrote the placeholder into the data and ended with success. A
  saved plan keeps the placeholder, and the value is filled in when the plan is applied.
- **An error in such a run quotes `{{ env.NAME }}` and not the value,** in both modes. Where
  DuckDB's own words hold a part of the value, they are left out and the statement is shown as the
  contract writes it.

### Upgrade notes

- The value is put into the SQL as it is. Write an apostrophe in it twice, as in SQL: a single one
  now stops the statement of a plain local apply.
