### Changed

- **Keys of a source that differ only in case are one column where the contract masks or restricts it.** A
  DuckDB build takes the first one and leaves the others out, and a warning
  (`duckdb.columns.another_spelling`) names them. So of `mail` and `Mail` in the records of a JSON source,
  in the header of a CSV file, in a Parquet file or in a Postgres table, `mail` lands. This holds for
  contracts of every version, for the rules of every output of the build, and for the rows that a quality
  gate rejects. A name that a header has twice counts as well.
- DuckDB calls the second one `Mail_1`. A source can have a column of that name too, which lands: the build
  asks each header, each schema or every record for it. Where that cannot be read, the column is left out
  and named. `Mail_1` also lands where the contract gives it a rule of its own.
- Where each record of a JSON source lands as a whole in a column `json`, for example with more than 200
  keys, and the contract has no rule for that column, the keys that it masks or restricts are left out of
  it, in any spelling, and a warning
  (`duckdb.json.keys_left_out`) says so. A record that is no object and holds such a key, for example in a
  list, stops the load. A mask still needs a column of its name.
- An incremental load adds rows to a file as it is. Where the file has a column from an earlier run that
  can be another spelling, a warning (`duckdb.columns.stay_in_the_file`) says so. A run with
  `mode: full_refresh` writes the file without it. Partitions, tables, files in a bucket and the keys
  inside of a column `json` are not looked at for it.
- **`fluid mask` takes such keys for one column as well**, and names the others in its report and in
  `masking.json` (`leftOut`). Where it reads each record as a whole, as one map, and the map holds a key
  that the contract masks or restricts, it stops.
