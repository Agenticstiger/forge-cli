### Fixed

- **Each rule keeps its own dbt test.** Two bound rules on one column, for example `>= 0` and
  `<= 100` on `amount`, give two `dbt_utils.expression_is_true` tests, and two `valid_values`
  rules with different value lists give two `accepted_values` tests. Rules that ask for the same
  test give one: two equal bounds, two equal freshness rules, two equal row-count rules, or equal
  rules on a column the schema does not declare. The same holds for the dbt project `fluid` writes
  with the engine and for `fluid generate dbt-tests`.
- **A freshness rule whose selector holds a comma gives a named failing test.**
  `selector: "ts,ts2"` gives `fluid_freshness_columns_<rule id>`, because a freshness rule
  measures one clock. Write one rule per column.

### Upgrade notes

- A contract with two bounds, or two value lists, on one column now has both in its dbt tests, so a
  `dbt test` run that passed on the first can fail on the second.
- A freshness rule whose selector holds a comma fails with `fluid_freshness_columns_<rule id>`
  until it is written as one rule per column.
