### Fixed

- **The contract in a table's catalog entry is the one its author wrote.** `fluid apply` keeps
  the contract in the `fluid_contract` parameter of a Glue table and in the comment of a Snowflake
  table or view. The value of a variable no longer takes the place of its `{{ env.NAME }}`
  placeholder there, and a credential written into the contract is masked where forge recognises
  it.
- `fluid verify` warns when the contract recorded in a Glue table may hold a credential or the
  value of a variable. The warning names the table and not the value, and it does not fail the run.

### Upgrade notes

- Change each password and key that a recorded contract holds. `fluid apply` leaves the record of
  an existing Glue table as it is, and Glue keeps earlier versions of a table. The OpenTofu state
  of such a table holds the record too, now and in its earlier versions. A saved `main.tf.json` or
  plan file and the query history of Snowflake can hold an earlier one.
- The description, the labels, the tags, the domain and the layer of a table still show the value
  of a variable they use.
- The first `fluid apply` after the upgrade updates the comment of a Snowflake table or view when
  its contract has a placeholder or a credential.
