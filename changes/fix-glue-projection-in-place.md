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
  refused (`table_parameters_not_kept`). An Athena partition projection set by hand is kept
  the same way where the contract declares none, `injected` included, with one exception (see
  the upgrade notes).

### Upgrade notes

- No partitioned Glue table is replaced by the upgrade: the first apply of an unchanged
  contract plans no change for one made by an earlier release, unless the contract declares
  its projection and somebody edited that by hand (next point).
- Where the contract declares a projection, `projection.*` parameters edited by hand are now
  put back to it, and the apply waits for `--allow-data-loss` if that can hide rows. Declare
  the values in the contract instead. To keep a projection that a contract cannot declare,
  such as `injected` or a `date` range of your own, take away what makes the contract declare
  one: a key without `required: true`, or without its values, leaves the table unprojected.
- A projection that `fluid apply` wrote waits for `--allow-data-loss` when the contract no
  longer declares it. It is kept and named instead, and the gate does not hold it, if forge
  has no record of one for the table: the table had none when 0.53.0 or earlier last made it,
  or when a later release first partitioned it, or the names of its keys changed since.
  Athena then goes on reading the partitions it projects, but not those of new values, even
  registered ones. To turn it off, set `projection.enabled` to `false` on the table.
- Where forge has such a record, a projection set by hand in a form forge writes for that key
  (an `enum` on a string key, a `range` on an integer one) cannot be told from forge's. If the
  contract declares none, the apply waits for `--allow-data-loss`, which removes it. To keep
  it, declare the values in the contract, with `required: true`.
- A module from `fluid generate iac` that you plan with `tofu` yourself shows the removal of
  parameters set outside the contract, unless forge or AWS is known to set them. Add
  `parameters["<name>"]` to the table's `ignore_changes` to keep one.
- An earlier release run on a table after its projection changed in place plans to replace
  that table, and waits for `--allow-data-loss`. Use this release or later for it.
