### Fixed

- **Each stream of a DuckDB build keeps its own late rows.** With
  `watermark.allowedLateness` set, all streams of a build shared one table for their late
  rows. The `__late_events` file of the second stream also held the late rows of the first,
  under the first stream's column names. When the rows of the second stream did not fit that
  table, by the number or the types of the columns, it was not split at all: a warning was
  logged and its late rows stayed in the landed file.

### Upgrade notes

- If one DuckDB build reads two or more streams with `watermark.allowedLateness` set, landed
  files can hold late rows, and `__late_events` files can hold rows of another stream. With
  `mode: full_refresh` the next run writes both files again. An incremental build keeps the old
  rows: to load it again, remove its landed files, its `__late_events` files and its cursors
  (`.fluid/runs/<product id>/<build id>/cursors/`) together, while the source still holds
  every row.
