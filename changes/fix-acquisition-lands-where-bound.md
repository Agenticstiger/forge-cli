### Fixed

- **A DuckDB acquisition build no longer reports success for rows it left on this machine.** These
  bindings wrote `out/<stream>.parquet` here and exited 0. They are refused now, before anything
  connects, with what to change:
  - `aws` with a bucket, a database or a table, or `gcp` or `azure` with a bucket, and no
    `location.path`;
  - several streams with an `s3://`, `gs://` or `azure://` location, or a bucket. Write one build per
    stream;
  - a `location.bucket` from a variable that is not set;
  - `snowflake`, which DuckDB does not write.
- `platform: s3`, `glue`, `athena`, `redshift`, `gcs` or `google` with a bucket and a path lands in the
  bucket, as `aws` and `gcp` do. It landed in a local folder of that name.

Several streams on local exposes, as `fluid discover` writes them, land as before. So does an `aws`
binding with a local path and no bucket.

### Upgrade notes

- If such a build ran before, its rows are in `out/` beside the contract, and the table or bucket it
  names is empty. Add the path, or split the build, and run it again.
