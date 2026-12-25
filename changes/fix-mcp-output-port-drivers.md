### Fixed

- **The first calls on an MCP output port can arrive together.** Two calls right after the start
  could each open the DuckDB file, and one of them failed. The driver and its connection are made
  once now; the same goes for Snowflake, BigQuery and Athena.
- **`query` on an MCP output port reads a column named like a reserved word.** With a column such
  as `order` or `user`, every `query` failed on an expose that restricts columns or rows, and a
  filter or a dimension on it went wrong on any: on PostgreSQL `user` was the current role, not
  the column. The name is quoted now where the engine reserves the word; every other statement is
  as it was. A question that names a column called like a statement (`show`, `update`) is still
  refused, and no longer stops questions about the others.
- **Calls on a PostgreSQL output port run side by side.** All calls shared one connection, so one
  slow statement held up every client. A port opens up to eight connections now and keeps two of
  them. A call that finds none free within ten seconds is told that the database is busy and to
  try again; that does not count as a failure of the database.
- `sample`, and the read of a table's column types, stop at the statement timeout of the port.
  Only Athena had one for them.

### Upgrade notes

- An MCP output port can open up to eight connections to PostgreSQL. A role with a lower
  `CONNECTION LIMIT` works too: its calls wait for each other, ten seconds at most.
