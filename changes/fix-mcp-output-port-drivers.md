### Fixed

- **The first calls on an MCP output port can arrive together.** Two calls right after the start could
  each open the DuckDB file, and one of them failed. The driver and its connection are made once now;
  the same goes for Snowflake, BigQuery and Athena.
