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
  numbers (also `smallint` and `tinyint` in a CSV file), a number too large for it, or a whole
  number that a `double` does not hold exactly. The message names the column and shows no value.
- **An incremental load no longer leaves out rows without a word when its `cursor_field` is
  text.** As text, `10` comes before `9`. Where the contract declares the cursor as text and the
  source holds numbers, or dates that sort otherwise as text, the load stops and says which type
  to declare. Where the source itself holds the numbers as text, the load goes on as before, and a
  warning counts the rows it leaves out.
- **With DuckDB 1.5.0, an incremental load of a text cursor kept only the first eight characters
  of its position,** and the next load could bring rows in twice. It keeps the whole text now.
- **A decimal with more places than declared is rounded, and the run now says how many values
  were.**
- **`schemaPolicy: evolve_all` before 0.8 still lands the guessed types, and now warns** which
  columns did not land with their declared type.

### Upgrade notes

- **A run with `incremental_append` to a Parquet file can stop** where an earlier run wrote a
  column with a guessed type and it is now read with the declared one. Nothing is written. Move
  the file aside and load it again, or declare the type the file holds.
- In a contract of the FLUID 0.8.0 preview, a JSON file or an SQLite table can now stop at a value
  that its declared type does not hold, and a masked column is masked from the text of the value.
- In a contract of the FLUID 0.8.0 preview, an incremental load of a CSV file whose `cursor_field`
  is declared as text and holds numbers now stops. Declare it with a number type, such as `bigint`.
- A JSON file and an SQLite table give a number with a fraction as a double. Where it has more
  digits than a double holds, for a `decimal(38,2)` column from about 90 trillion on, the load
  stops. In a JSON file, write such a number as text, in quotes.
