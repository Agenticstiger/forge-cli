### Fixed

- **Two BigQuery tables of one name in two datasets are both created.** The module held one resource
  for both, and the last one in the contract won: the other table was missing. The same goes for
  names in one dataset that differ only in `-` and `_`, and for the row access policies of such
  tables: each table gets its own.

### Upgrade notes

- Tables whose names meet like this have a new address in the OpenTofu state, with the dataset in it,
  and so have their row access policies and partition triggers. All other addresses are unchanged.
  `fluid apply` reads in its plan which table the state holds and moves it with all that belongs to
  it. It does the same when a second table of the name joins the contract later, or leaves it.
- The table that was missing is created. If it exists in BigQuery already, `fluid apply` adopts it,
  and gives it the row access policies of the contract, which it did not have: look who could read it.
  A table that the contract partitions, or that has a decimal with a precision, is adopted only if
  its labels name this product and nothing of its rows, columns or partitioning would change.
  Otherwise the data-loss gate stops, and names each difference and what to do. `--allow-data-loss`
  does not help there: the provider refuses to delete a table that was just taken into the state.
- If you apply the module of `fluid generate iac` yourself, run the `tofu state mv` commands it prints
  before you plan. Without them `tofu apply` keeps the live table, its rows and its row access
  policies, but fails, since they exist already, and a grant on the table alone can be lost until the
  next good apply. The state has then forgotten them: take them in again with `tofu import`.
- When one of two such tables leaves the contract, the other one's address changes back, and
  `fluid generate iac` cannot know that: a plain `tofu apply` of the new module then plans to destroy
  the table that stays. Use `fluid apply`, or first move that table, its `terraform_data` with
  `_partitioning` in the name and its row access policies to the addresses in the new module. An
  unattended pipeline needs this before it runs.
- Upgrade every runner that shares a state together, and make saved plans again: an earlier version
  does not know the new addresses.
- Two tables that differ only in their `project` need `project` on both exposes, and a dataset that
  exists in the second project.
- In a shared pool's dataset, a grant for every expose is refused when two table names there differ
  only in `-` and `_`. Rename one of the tables.
