### Fixed

- **`fluid apply --mode create-only` no longer overwrites a local file.** The mode fails when the
  target exists. For a CSV or Parquet file of the local provider it wrote over the file and
  exited 0. It now exits 1 with `local_target_exists` and names every existing file before
  anything is written, so a run with one new and one existing target writes neither.

### Upgrade notes

- A pipeline that runs `--mode create-only` again and again on local files now fails from the
  second run on. Use `--mode amend` to write the files again.
