### Fixed

- **A completeness rule with a threshold allows the share it names.** `threshold: 0.95` gave
  dbt's `not_null`, which fails on the first empty value. It is now
  `dbt_utils.not_null_proportion` with `at_least: 0.95`, and `fluid import dbt` reads that test
  back as a completeness rule with its threshold. No threshold, or 1, is `not_null` as before.
  A comparison that test cannot make (`>`, `<`, `!=`) and a threshold outside 0 to 1 give a
  test named `fluid_completeness_operator_<column>` or `fluid_completeness_threshold_<column>`,
  which fails.
  On an empty table the dbt test passes, as `not_null` always did, while `fluid test` reads the
  share of no rows as 0, below any `>=` threshold; add a row-count rule where a table must not
  be empty.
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
- **`fluid generate dbt-tests` nests a test's inputs under `arguments:` where dbt reads that.**
  dbt Fusion refuses the flat form the command always wrote. It now asks the dbt you would run,
  as `fluid generate transformation` does: Fusion and dbt-core from 1.10.8 get `arguments:`, an
  older dbt-core and a machine with no dbt get the flat form. `--dbt-test-arguments nested` or
  `flat` names the form where dbt is not installed.
- **`fluid import dbt` keeps a percentile measure with its percentile.** A measure with
  `agg_params: {percentile: 0.95}` was dropped. Its percentile and `use_discrete_percentile` are
  now the measure's `aggParams`, and an approximate percentile is imported as an exact one, which
  the report says. A percentile outside 0 to 1, or a parameter the importer does not know, still
  drops the measure, and the report says why.
- **`fluid import dbt` makes a column required, or a key, only for a test that fails the run.** A
  `not_null` or `unique` test with `severity: warn` wrote `required: true` or an identifier, so a
  test generated from the contract failed where the project only warned. The rule itself keeps
  `severity: warn`. A `relationships` or range test that only warns is still imported as a
  validation rule, which has no severity, and the report says that the warning is lost.
- **`fluid import dbt` no longer reads a partial dbt test as a rule on every row.** A test with a
  `where` or a `row_condition`, or one whose `error_if` or `warn_if` allows failing rows, was
  imported as if it held for every row. No rule is written for it now, and the report names the
  test and the reason.
- **`fluid generate transformation` writes no `not_null` test beside a model contract's
  `not_null` constraint** when the column's completeness rule only warns. The constraint already
  holds the column.

### Upgrade notes

- `dbt test` no longer fails on a violated `warn` or `info` rule. Set `severity: error` on a
  rule that must stop the run, then generate the tests again.
- A rule whose selector is `first name` or a quoted `"first name"` now gives a test that always
  fails. The quoted form ran on some warehouses, and on others, such as BigQuery, it compared a
  text and passed whatever the column held. Name a plain column in the rule, or write that check
  as a dbt test of your own.
- A dbt project with a completeness threshold below 1 now needs the `dbt_utils` package. The
  generated `packages.yml` names it. `dbt deps` reads the one beside `dbt_project.yml`, and
  `fluid generate dbt-tests` writes it beside `--out`: move its entries there if the two differ.
- A completeness rule that compares with `>`, `<` or `!=`, or whose threshold is not between 0
  and 1, now gives a test that always fails. Write `threshold: 0.95`, not 95, with `>=`, `<=` or
  `==`.
- A contract imported again can hold fewer required columns, keys and rules than before. The
  import report lists each partial test; write the check it makes as a rule of your own.
