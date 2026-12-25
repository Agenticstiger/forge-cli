### Added

- **A duckdb build registers the partitions of a Glue table without Athena
  partition projection.** Athena read none of them until someone ran `MSCK REPAIR
  TABLE`. The run record says what happened in `facets.partition_registration`.
  An apply that runs the build and reports its run to `FLUID_CC_ENDPOINT` sends it
  too.
- **`fluid verify` warns about partition folders a projected table never reads**,
  and about projection parameters on a table with no partition keys.

### Changed

- **A duckdb build into a projected Glue table refuses rows Athena would never
  read**: a partition key outside the declared enum or integer range, or a date
  before 1970-01-01 or not written as `yyyy-MM-dd` (a timestamp column, say).
  The stream fails before anything is written. If the source changes between that
  check and the write, it fails after it: remove that run's files before running
  again.
- **A partition key column is written in the contract's spelling.** A source column
  `Region` under the key `region` now lands as `region=<value>/`, which Athena reads.

### Upgrade notes

- An existing unprojected partitioned table: its next duckdb build registers every
  `<key>=<value>/` folder under the table's location, those of earlier runs too, so
  Athena starts to return all of those rows. The build's identity needs
  `glue:GetTable`, `glue:GetPartitions`, `glue:BatchCreatePartition` and
  `s3:ListBucket`, and the Lake Formation permissions of the table where it governs the
  table; without them the build still succeeds and warns.
- Folders whose value Athena cannot read as the key's type are left out and counted in
  `skipped_folders`, and so are those an earlier run wrote in another spelling of the
  key. Before you remove the latter, check that no partition points at them and that
  their rows are in the new folders.
- A partition that is registered at another folder than the one of its value is left as
  it is. The build warns and records `PartitionLocationMismatch`.
- Registration costs one list call for each folder above the last partition level,
  plus one page for each 1,000 partitions, and at most 2,000 list calls: beyond
  that nothing is registered.
- An existing projected table whose source holds keys outside the declared values:
  its build now fails, naming the key. Widen the declaration or correct the rows. The
  check reads the source once more before the write, which takes time on a large table.
