### Fixed

- **A DuckDB build reads back from the store it wrote to.** With a `connection.s3` block, for MinIO or
  another store than Amazon's, the rows went to that store, and the connection that reads them back
  asked Amazon with the credentials it found on the machine. An incremental load then failed after
  it had written, and the next run read everything again.
