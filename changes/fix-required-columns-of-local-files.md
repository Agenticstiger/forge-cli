### Fixed

- **`fluid test` judges a required column of a local file by its data.** A CSV or JSON
  file cannot say that a column holds no null, and forge reads no such rule from a Parquet file, so
  every required column of a local expose gave the warning "has incorrect mode", and a null in one
  gave nothing more. A required column without a null is no
  finding now. One with nulls is an error that names the column and how many.

### Upgrade notes

- `fluid test` now fails for a local expose whose required column holds nulls. Fill the column in
  the build, or declare it with `required: false`.
