### Fixed

- **An incremental load into a JSON output without a row goes on.** A first load of a DuckDB build that
  found no row stopped with a `Binder Error` and left an empty file. Every later load stopped at that
  file (`JsonAppendSchemaError`) until somebody deleted it. Now the first load ends with success, and
  the next one adds its rows, also to an empty file that an earlier version left.
- **A JSON source without a record adds nothing.** DuckDB has a column `json` for an empty file. An
  incremental load ended with a `Binder Error` at it, and could leave that column in the table for good,
  and a full refresh replaced the table by one with that column only. Now the table keeps the columns
  that the contract declares, and the load ends with success.
