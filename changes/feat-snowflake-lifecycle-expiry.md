### Added

- **A Snowflake table deletes the rows older than its `lifecycle.retention` when the expose
  says `lifecycle.expire: true`.** `fluid apply` attaches a storage lifecycle policy to the
  table on the one DATE or TIMESTAMP column `binding.location.partitionBy` names. On a DATE
  column it keeps the rows dated within `retention` days of today; on a TIMESTAMP column, the
  rows of the last `retention` x 24 hours, a TIMESTAMP_NTZ column read in the account's time
  zone. A row whose column is NULL is never deleted. Years and months count as 365 and 30 days
  and a part of a day rounds up, as on S3 and BigQuery.
  Snowflake runs the policy first within minutes of the apply, then about once a day, on
  serverless compute (`STORAGE_LIFECYCLE_POLICY_EXECUTION`), and the plan says what each policy
  deletes, when and at what cost. `fluid validate` refuses `expire` on a view or an Iceberg
  table, without a `retention`, with a period of zero (a part of a day rounds up to one day),
  without `partitionBy`, or with an age column that is not one DATE or TIMESTAMP column of the
  schema, and two exposes of one table that expire it differently. `binding.location.partitionBy`
  is read on a plain Snowflake table only with `expire`.
- **The first attachment of a storage lifecycle policy needs `--allow-data-loss`**, as does a
  change that deletes more (a shorter `retention`, another column). A longer `retention`, or
  removing `expire`, deletes nothing and is not gated. When the age column is new, or gets another
  type, in the same change, and the build has not made it so yet, no flag lets the apply on: it
  stops before it changes anything and names the table, the column and the expose that reads it.
  Only the apply after a build, and one that puts a mask or a row filter back, go on.
- **The apply after a build attaches the policy again.** A build that recreates the table with
  CREATE OR REPLACE creates it with no policy; the module's apply after the build attaches the
  same policy again, without the flag, when the plan shows that the table had it and was made
  again since. When the plan cannot show it, that apply is refused and says to run
  `fluid apply --allow-data-loss`.
- **A missing age column does not hold back masks and row filters.** When the table does not have
  the column, the apply after a build, and one that puts a mask or a row filter back on a table,
  names the column and goes on without the flag. Everything else goes back on, Snowflake refuses
  the policy, so no row is deleted, and the run fails. A saved plan still needs the flag there, as
  the table may have the column by the time it is applied.
- **A policy someone detached by hand does not come back without the flag.** The rows kept since
  would all be deleted at once, so the next `fluid apply` is refused without `--allow-data-loss`
  and says why. To stop deleting rows for good, remove `expire` and
  `binding.location.partitionBy`, then apply; rows are deleted until that apply has succeeded.
- **`fluid verify` checks the policy.** A `storage_lifecycle` dimension compares the policy
  attached to the table, its column and its body with the one the contract declares.

### Known issues

- When someone detaches the policy by hand and the table is then made again before the next
  `fluid apply` (a build outside fluid, a restore), that apply attaches the policy without the
  flag. To keep the rows, remove `expire` and
  `binding.location.partitionBy`, then apply; rows are deleted until that apply has succeeded.
- When the apply after a build fails part way, the next `fluid apply` may no longer see that the
  build made the table again. It then needs `--allow-data-loss` to attach the policy, and a mask
  or a row filter still missing waits for that run.
- A saved plan that makes `retention` longer can shorten a period that someone made longer still
  on Snowflake after the plan was saved. `fluid apply` on the contract plans again and is refused.

### Upgrade notes

- A Snowflake expose that already says `lifecycle.expire: true`, which deleted nothing on
  Snowflake before, starts deleting rows on the first `fluid apply` that passes
  `--allow-data-loss`. Without the flag that apply is refused, and its plan shows the policy
  first. Snowflake deletes the matching rows within minutes of that apply. A deleted row stays
  readable with `AT` or `BEFORE` for the table's Time Travel retention and can be copied back
  from there; after that it is gone.
- Such an expose also needs `binding.location.partitionBy` naming one DATE or TIMESTAMP column
  of its schema, or `fluid validate` refuses it.
