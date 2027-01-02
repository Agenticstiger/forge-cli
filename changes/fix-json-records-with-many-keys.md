### Fixed

- **From FLUID 0.8 on JSON records with more than 200 keys land as the columns that the contract declares.**
  DuckDB makes one map of a record with so many keys, and a single column `json` landed. Now each key is a
  column, however few records have it. Where more than 200 keys are not declared, the stream stops and
  nothing of it is written: so many are data, and as columns they need gigabytes. The message says what
  helps: put them into one object of the record and declare that as `json`, or, in a full refresh, declare
  one column `json`. With DuckDB 2.0 it also stops at a record with a key without a name (`""`) among so
  many, of which DuckDB makes no column.
- **A record that lands as one map is said.** That is so in a contract before FLUID 0.8, and where no
  column is declared. The load is as it was, and a warning (`duckdb.json.records_as_map`) names the way
  out.
