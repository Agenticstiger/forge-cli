### Fixed

- **A Snowflake module with many tables builds in seconds.** Every table's COMMENT carries the
  contract as YAML, masked, and `fluid plan` and `fluid apply` worked out that YAML and the
  contract's secret values again for each table, so the module of a contract with 300 table
  exposes of 40 columns took minutes to build. They are now worked out once per build, and
  tables whose comments read the same are masked once; the comments are the same bytes as before.
