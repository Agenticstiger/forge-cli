### Fixed

- **forge takes back its own partitioned Glue table after the OpenTofu state was lost.** The
  record of the table's partition keys is then new to the state, and OpenTofu planned to delete
  the table and make it again. Where the table has the partition keys the contract declares, by
  name, type and order, the declared location and this product's marker, `fluid apply` now keeps
  it, with its versions, registered partitions, parameters set by hand and Lake Formation
  permissions, and records the keys. `fluid plan --tofu` plans the same. An apply that ended half way, with the
  table in the state and not the record, is taken up the same way, and `fluid diff` and
  `fluid verify --state-drift` show it so. A plan that does not show the table kept is refused
  (`table_layout_not_kept`). Dropping a value of a projection the contract still declares needs
  `--allow-data-loss` as before, and where the contract declares none any more, the live one is
  kept and named. A Lake Formation grant the contract changed meanwhile is still replaced, and a
  table forge did not make is refused as before. As for every table after a lost state, Lake
  Formation grants are given again, not imported: one the contract dropped meanwhile stays, and
  you revoke it by hand.
- **The data-loss gate says why a partitioned Glue table would be replaced.** It counted one
  destroyed resource and named only `--allow-data-loss`, which deletes the table. It now names the
  table, the partition keys or the location it has and the ones the contract declares, and what
  goes with the old table: its versions, registered partitions, parameters set by hand and Lake Formation
  permissions. The first way it names keeps the table, the flag comes last. `fluid plan --tofu`
  says the same.
