### Fixed

- **A new column of a Snowflake table and what reads it can no longer cost the table its semantic
  view.** When one change added a column to a table that already exists and a dimension, a measure,
  a key, a relationship or a quality rule over it, `fluid apply` dropped the old semantic view and
  its grants, failed on the new one, and never reached the build that adds the column. It now stops
  before it changes anything, names the table, the column and everything in the contract that reads
  it, and says how to go on: apply the column alone with the build, then add what reads it.
  `fluid plan --tofu` says ahead that the apply will stop. Two applies name the column and go on:
  the one after a build, so grants, masks, row filters and tags go back on a table the build
  created again, and one that puts a mask or a row filter back on a table something else created
  again.
