### Changed

- **The quality rules of a contract of FLUID 0.8.0 are read as that version defines them.** A
  contract of 0.7 is read as before. In 0.8.0:
  - `completeness`, `uniqueness`, `valid_values` and `accuracy` are shares of rows from 0 to 1.
    Without a `threshold` the share has to be 1, and without an `operator` it is `>=`.
  - In `valid_values` a value is allowed only when it meets everything its column says (the
    levels of an `enum(...)` type and every `enum`, `regex` and `range` validation rule, an
    `enum` list split at commas only), the rule's description and keys outside the schema say
    nothing, and what cannot be read or looked up makes a pass "not checked".
  - An Athena partition projection splits a column's `enum` list at commas only too.
  - `accuracy` is the share of rows that are right, as the rule's description says, so it is
    reported as not checked. To have values checked, write what a right value is in the
    column's `validationRules` and add a `valid_values` rule.
  - `freshness` compares the age of the newest value with `window` by the `operator`
    (`<=` when none is named).
  - A rule that cannot be checked, such as one with a `window` that cannot be applied, is
    reported as not checked. It is never a pass and it stops no run.
  - An output without rows, or a column without any value, gives most rules nothing to measure.
    `fluid test` reports this as a third result, "nothing to measure": no pass, no failure. The
    JSON report has `nothing_to_measure` on the rule and `checks_nothing_to_measure` in its
    summary, JUnit marks the case as skipped, and `--results-table` writes no row. A script
    that reads `passed` should read `not_checked` and `nothing_to_measure` too.
  - The dbt tests, the SodaCL and ODCS exports, the Databricks checks and the Snowflake data
    metric functions say a rule as `fluid test` measures it, or leave it out and say so. They
    have no "nothing to measure": what they report on an empty table is their own answer, so
    ask `fluid test` there.
  - `fluid validate` no longer suggests moving a rule to `contract.invariants[]`, which a
    contract of 0.8.0 cannot declare.

### Fixed

- **In a contract of 0.7, a column's list of allowed values with `|` between them is now several
  values in the dbt tests and the ODCS export**, as `fluid test` always read it. That list is a
  `validationRules` entry of type `enum`, so `GOOD | SUSPECT` there no longer becomes one value.
  A list written in a rule's description is split at commas only: with `|` it stays one value,
  in the dbt tests and in `fluid test`. This repairs a known issue of 0.57.0.
- **In a contract of 0.7, a `valid_values` rule that names no values takes them from its column
  in the dbt tests**, so `fluid generate dbt-tests` no longer writes a test that dbt does not
  find. When the column declares a pattern, a range or a reference, no list says it: the rule
  is left out with a warning, and `fluid test` still checks it. A rule with no values anywhere
  keeps the failing `fluid_valid_values_<column>` name, as `fluid test` fails it too. This
  repairs the second half of the same known issue.
