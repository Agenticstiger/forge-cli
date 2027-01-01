### Fixed

- **A column that a folder names (`year=2026`) is read as declared by a DuckDB build,** for CSV,
  JSON and Parquet files. It counts as text, the text of the folder, so `month=01` declared
  `string` keeps its nought. In a contract before FLUID 0.8 this applies only where the load
  stopped before. From 0.8 on it applies to every declared column. A value that the declared type
  does not hold stops the stream. A CSV contract no longer ends in `Binder Error: COLUMN_TYPES`.
- **A preview of FLUID 0.8.0 reads one JSON file faster** where a column declared `bigint` or
  `int64` holds whole numbers only.
- **"Script not found" names the two paths that were tried.** It named `fetch.py.py` for a build
  whose `model` is `fetch.py`.

### Upgrade notes

- In a contract of the FLUID 0.8.0 preview, a column that a folder names now lands with its
  declared type. It landed with the type DuckDB gave the folder, so a `year` declared `string` was
  a number. A run that appends to a Parquet file with the old type can stop. Move the file aside
  and load it again, or declare the type the file holds.
- In such a contract, a load can now stop at a folder name that the declared type does not hold,
  and an incremental load whose `cursor_field` is such a column, declared as text and holding
  numbers, now stops. Declare it with a number type, such as `bigint`.
