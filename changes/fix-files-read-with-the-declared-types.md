### Fixed

- **A first load no longer stops with "source schema drift detected" where the file holds what
  the contract declares.** In a contract before FLUID 0.8, a DuckDB build now reads a column of a
  CSV file, a JSON file or an SQLite table with its declared type where the guess would stop the
  run: a decimal amount, a postal code declared `string`, a `double` of whole numbers, an
  `integer` under `schemaPolicy: strict`, and `int64`, `float64`, `uuid` and `json`. Every other
  column, and every load that succeeded before, is read as before.
- **A contract of the FLUID 0.8.0 preview reads JSON files and SQLite tables with the declared
  types,** as it already read CSV files.
- **A value the declared type would change stops the stream,** such as `3.7` in a column of whole
  numbers (also `smallint` and `tinyint` in a CSV file) or a number too large for it. The message
  names the column and shows no value.
- **A decimal with more places than declared is rounded, and the run now says how many values
  were.**
- **`schemaPolicy: evolve_all` before 0.8 still lands the guessed types, and now warns** which
  columns did not land with their declared type.

### Upgrade notes

- **A run with `incremental_append` to a Parquet file can stop** where an earlier run wrote a
  column with a guessed type and it is now read with the declared one. Nothing is written. Move
  the file aside and load it again, or declare the type the file holds.
- In a contract of the FLUID 0.8.0 preview, a JSON file can now stop at a value that its declared
  type does not hold, and a masked column is masked from the text of the value.
- A JSON file and an SQLite table give a number with a fraction as a double. Where it has more
  digits than a double holds, for a `decimal(38,2)` column from about 90 trillion on, the load
  stops. In a JSON file, write such a number as text, in quotes.
