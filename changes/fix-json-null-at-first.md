### Fixed

- **A JSON field that is null at first keeps its later values.** With DuckDB 2.0, which a fresh
  install takes, a field that was null in the first 20,480 records, or in the first 32 files, was
  null in every record that landed. The run ended with success and no word about it. Now the types
  come from the whole file there, and a value further down lands like one at the top. The same goes
  for a field inside of an object or a list, for a JSON output that late rows are split off, for a
  SQL build that reads a JSON file, for the rules of `fluid test`, for `fluid mask` and for the
  answers of the MCP server.
  - **Was a file loaded with DuckDB 2.0 and is such a column empty?** Load the file once more.
- **A field that first comes in a later JSON file is kept.** With DuckDB 2.0 a load of several files
  (`in/*.json`) left out a field that first came in the 33rd file or later, or after 20,480 records
  of a file, without a word and even where the contract declares it. Every record of several files
  is looked at now.
  - **Does a column miss that a later file has?** Load the files once more.
- **A JSON field without any value fits its declared type again.** With DuckDB 2.0 a declared date
  or number that was null in every record stopped the load with `type_changed`, and `fluid test`
  was red for a declared string. Such a column now lands as declared, and an append takes the file
  of an earlier run that holds it.
