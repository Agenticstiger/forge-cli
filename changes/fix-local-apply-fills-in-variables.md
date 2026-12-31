### Fixed

- **A plain local `fluid apply` fills in `{{ env.NAME }}` in the SQL of a build,** as
  `--mode amend-and-build` does. It wrote the placeholder into the data and ended with success. A
  saved plan keeps the placeholder, and the value is filled in when the plan is applied.
- **An error in such a statement quotes `{{ env.NAME }}` and not the value,** in both modes.
