### Fixed

- **A DuckDB acquisition build no longer reports success for rows it left on this machine.** These
  bindings wrote `out/<stream>.parquet` here and exited 0. They are refused now, before anything
  connects, with what to change:
  - `aws` with a bucket, a database or a table, or `gcp` or `azure` with a bucket, and no
    `location.path`;
  - several streams with an `s3://`, `gs://` or `azure://` location, or a bucket. Write one build per
    stream;
  - a `location.bucket` from a variable that is not set;
  - a platform that DuckDB does not write: `snowflake`, `kafka`, `confluent`, `postgres`, `pgvector`,
    `kubernetes`, `other`. Bind the expose as `local` to keep a file on this machine;
  - `gcp` or `azure` without a bucket, such as a Pub/Sub topic, and a Kinesis stream or Redshift on
    `aws`;
  - several streams when a later output is a BigQuery or Databricks table. The first output was looked
    at, and the others were left out.
- `platform: s3`, `glue`, `athena`, `redshift`, `gcs` or `google` with a bucket and a path lands in the
  bucket, as `aws` and `gcp` do. It landed in a local folder of that name.

Several streams on local exposes, as `fluid discover` writes them, land as before. So does an `aws`
binding with a local path and no bucket. A further output on `pgvector`, `kafka` or `confluent` is a
warning: another stage delivers it.

### Upgrade notes

- If such a build ran before, its rows are in `out/` beside the contract, and the table or bucket it
  names is empty. Add the path, or split the build, and run it again. A build with an
  incremental mode goes on from its last position, whatever the place: before its first run into the
  bucket or the table, remove `.fluid/runs/<product>/<build>/cursors/`, or only newer rows arrive there.
  That also holds for a build with `platform: s3`, `glue`, `athena`, `redshift`, `gcs` or `google` whose
  rows went to a local folder before. In a bucket, `incremental_append` needs `partitionBy` for
  a Glue table, and another path in each run without one.
- A build that wrote `out/` on purpose for such an expose needs `platform: local`.
