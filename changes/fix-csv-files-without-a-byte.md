### Fixed

- **A CSV file without a byte is a file without rows, where the contract declares its columns.** It has no
  column either, and DuckDB ends at it as soon as it is given the type of a column. So one empty file
  among several stopped the load (`COLUMN_TYPES error`), and a load from empty files only ended with
  `No columns found`. Now such a file adds nothing, and the load ends with success, in contracts of
  every version. An incremental load from empty files only needs its cursor among the declared columns.
