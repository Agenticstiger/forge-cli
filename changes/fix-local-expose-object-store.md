### Fixed

- **`fluid apply` refuses a URL location the local provider cannot write, instead of making a
  folder of that name.** An expose on platform `local` at `s3://bucket/out/x.csv` was written
  to `./s3:/bucket/out/x.csv`, and the apply reported success. In a mode that runs no build, the
  default included, it now exits 1 with `local_object_store_unsupported` before anything is
  written, for `s3://`, `S3://`, `gs://` and any other URL.
- In such a mode, `fluid plan` and `fluid apply --dry-run` warn of such a location and go on.
  `fluid plan` warns only if the contract writes the location out, not if it comes from an
  environment variable.
- In a mode that runs the builds, a SQL output whose location comes from an environment
  variable and is no S3 object (`gs://bucket/x.csv`, `s3://bucket/dir/`) fails the same way. It
  was written to a local folder of that name, and the apply reported success.
- With `--mode amend-and-build`, a Parquet expose whose `s3://` location comes from an
  environment variable is written to that object. For a location without a `.parquet` or `.pq`
  suffix, the rule that adds one made `s3:/` of `s3://`, and the file went to a local folder.
- An expose that a build runner lands in a bucket no longer leaves an empty `s3:` folder
  behind.

### Upgrade notes

- An expose the local provider writes needs a local `binding.location.path`. A build with
  `properties.sql` and one expose can write its rows to an `s3://` location: run
  `fluid apply --mode amend-and-build`. This also holds for a contract applied with
  `--provider local`.
