### Fixed

- **The first calls on an MCP output port can arrive together.** Two calls right after the start could
  each open the DuckDB file, and one of them failed. The driver and its connection are made once now;
  the same goes for Snowflake, BigQuery and Athena.
- **`query` on an MCP output port reads a column named like a reserved word.** With a column such as
  `order` or `user`, every `query` failed on an expose that restricts columns or rows, and a filter or
  a dimension on it failed on any. The name is quoted now where the engine reserves the word; every
  other statement is as it was. A question that names a column called like a statement (`show`,
  `update`) is still refused, and no longer stops questions about the others.
