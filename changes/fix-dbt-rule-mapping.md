### Fixed

- **A rule's `severity` reaches its dbt test.** `fluid generate dbt-tests` and
  `fluid generate transformation` write `config: {severity: warn}` on the test of a `warn` or
  `info` rule, so `dbt test` reports a violation and does not fail. An `error` or `critical`
  rule keeps dbt's own default, which fails. Where a rule that warns and a column's own
  constraint (`required`, a key, a value list) ask for the same check, the constraint still
  fails the run.
- **A completeness or valid_values rule over several columns gives each column its test.** The
  generated file held one column called `a,b`, which no table has.
- **A rule's column name is checked before it reaches a dbt test's SQL.** A selector that is not
  a plain column name (letters, digits, `_` and `$`, with a dot between the parts of a nested
  field) gives a test named `fluid_<type>_column_name_<rule id>`, which fails and names the rule.
- **`fluid import dbt` gives every imported rule its own id.** Two tests of one type on one
  column got the same id; the second is now numbered (`orders_valid_values_status_2`).

### Upgrade notes

- `dbt test` no longer fails on a violated `warn` or `info` rule. Set `severity: error` on a
  rule that must stop the run, then generate the tests again.
- dbt refuses a project whose tests came from a rule with a selector such as `first name` or
  `"first name"`, where only that rule's test failed before. Name a plain column in the rule, or
  give the column a plain name in the table.
