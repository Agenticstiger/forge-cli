### Fixed

- **A new value of a projected partition key updates the Glue table in place.** Adding
  a value to the `enum` of a `partitionBy` column, or widening the `range` of an integer
  one, planned a replacement of the whole table, which waited for `--allow-data-loss`.
  `fluid apply` now updates the table's Athena partition projection and keeps the table.
  Changing the partition keys themselves replaces the table as before.
- **A projection change that can hide rows waits for `--allow-data-loss`.** Dropping an
  `enum` value, narrowing a range, or turning projection on or off leaves the files in S3,
  but Athena no longer reads every partition it read before. The apply stops and names the
  table and what changes: for a dropped value or a narrowed range, also the column and the
  values or the range.
- **Table parameters set outside the contract are kept.** `fluid apply`, `fluid plan --tofu`,
  `fluid diff` and `fluid verify --state-drift` leave a parameter that a crawler, an engine
  or a person set on a partitioned Glue table as it is. The apply and `fluid plan --tofu`
  name the ones they keep that forge does not know. A plan that would still remove one is
  refused (`table_parameters_not_kept`).

### Upgrade notes

- No partitioned Glue table is replaced by the upgrade: the first apply of an unchanged
  contract plans no change for one made by an earlier release, unless its `projection.*`
  parameters were edited by hand (next point).
- `projection.*` parameters edited by hand on a partitioned Glue table are now put back to
  what the contract declares. Declare the values in the contract instead.
- A module from `fluid generate iac` that you plan with `tofu` yourself shows the removal of
  parameters set outside the contract, unless forge or AWS is known to set them. Add
  `parameters["<name>"]` to the table's `ignore_changes` to keep one.
- An earlier release run on a table after its projection changed in place plans to replace
  that table, and waits for `--allow-data-loss`. Use this release or later for it.
