### Fixed

- **A JSON field that is null at first keeps its later values.** With DuckDB 2.0, which a fresh
  install takes, a field that was null in the first 20,480 records, or in the first 32 files, was
  null in every record that landed. The run ended with success and no word about it. Now the types
  come from the whole file there, and a value further down lands like one at the top. The same goes
  for a field inside of an object or a list, for a JSON output that late rows are split off, for a
  SQL build that reads a JSON file, for `fluid mask` and for the answers of the MCP server. Every
  other file is read as before.
  - **Was a file loaded with DuckDB 2.0 and is such a column empty?** Load the file once more.
