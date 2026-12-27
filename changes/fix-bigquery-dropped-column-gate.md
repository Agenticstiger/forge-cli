### Fixed

- **A column taken out of a BigQuery contract no longer goes with its data without a word.** The
  apply ran `ALTER TABLE ... DROP COLUMN`, and the data-loss gate did not stop it, because the plan
  shows a change and no removal. `fluid apply` now stops and names the table and its columns, and
  `fluid plan --tofu` says that the apply will stop, without the names. `--allow-data-loss` lets the
  drop through, as on the other clouds.

### Upgrade notes

- **An apply stops where the live BigQuery table has a column that the contract does not name**, for
  example because a dbt model writes more columns than the contract declares. Such a table has the
  column today, so it is the first `fluid apply` after the upgrade that stops. To look beforehand
  without changing anything, run `fluid apply --mode dry-run`, which names the table and the column.
  Until now the apply dropped the column, and the next build wrote it again. Name it in the contract
  to keep it. If it is not wanted, take it out of the model's SQL and give `--allow-data-loss` once
  to drop it. A contract that names no columns is not stopped, since nothing is dropped then.
- The apply that follows a dbt build in the same run, and puts row access policies, policy tags or a
  partition expiry back, is not stopped by a column added since the run's first apply. It drops that
  column and its values, as before, and warns of it. Name the column in the contract to keep it.
- To rename a column without losing its values, declare the new one beside the old one, copy the
  values, and take the old one out afterwards, with `--allow-data-loss`. A rename in one step
  replaces the whole table, which the gate stopped before as well.
- A column that an earlier apply dropped can be restored with BigQuery's
  [time travel](https://docs.cloud.google.com/bigquery/docs/time-travel), as long as the dataset's
  time travel window reaches back to before the drop.
