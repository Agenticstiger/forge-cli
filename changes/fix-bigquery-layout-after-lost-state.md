### Fixed

- **`fluid apply` gets on with a BigQuery table again after the OpenTofu state was lost.** For a
  partitioned table, or one with a decimal that has a precision, the plan was to delete the table
  with its rows and make it again, though it was as the contract declares it: the data-loss gate
  stopped, and with `--allow-data-loss` the provider refused to delete the imported table, so no
  apply went through. `fluid apply` and `fluid plan --tofu` now keep the table and put the missing
  record into the state. That needs the table to be this product's by its labels, to be at the
  declared place, and to be one in which nothing would change: the declared partitioning, the same
  columns with the same types and modes, and no new or shorter expiry. Labels, descriptions and the
  clustering are brought to the contract in place, as in any apply. Row access policies and policy
  tags that the table has are not taken back into the state.
- **The data-loss gate says why such a table stays with it**: each difference, for example a required
  column that a dbt build left optional, or that the table is another product's. It names the change
  of the contract that keeps the table, where there is one. To lose the table instead, it names the
  command that deletes it, since the flag does not.
