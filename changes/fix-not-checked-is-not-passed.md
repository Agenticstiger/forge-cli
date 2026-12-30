### Changed

- **A rule that cannot be checked is reported as "not checked", not as passed.** This
  holds for a `freshness` rule without a `window`, an `anomaly_detection` rule on `*`
  without a `threshold` while the table has rows, and a `schema` rule on an expose that
  declares no columns. `fluid test` counts them apart ("1 passed, 2 not checked"), the
  JSON report adds `checks_not_checked` to its summary and `not_checked` to the rule
  (whose `passed` is then false), JUnit marks the case as skipped, and
  `--results-table` writes no row for it. `fluid validate` names each in a note. The
  exit code does not change, also with `--strict`. To have the rule checked, state the
  `window`, the `threshold` or the columns. A script that reads `passed` in the JSON
  report should also read `not_checked`.
- **The schema error for a boolean where a text is expected says to quote it.** YAML
  reads `NO`, `yes`, `on` and `off` as true or false, so write `"NO"`.
