### Fixed

- **The data-loss gate says why a partitioned Glue table would be replaced.** It counted one
  destroyed resource and named only `--allow-data-loss`, which deletes the table. It now names the
  table, the partition keys or the location it has and the ones the contract declares, and what
  goes with the old table: its versions, registered partitions, parameters set by hand and Lake Formation
  permissions. The first way it names keeps the table, the flag comes last. `fluid plan --tofu`
  says the same.
