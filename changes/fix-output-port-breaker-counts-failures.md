### Fixed

- **The circuit breaker of an MCP output port trips when the engine fails.** A failed read was
  recorded as a success, so the breaker never opened. These failures count now: a connection
  that cannot be opened, a connection lost or a server error (500, 502, 503) while a call
  runs, and any engine error of a `sample` that no row filter narrows, a timeout included. A
  refused input, a missing identity, and an error or a timeout of what is the caller's own (a
  statement or values in `query` and `query_sql`, a row filter in `sample`) do not count,
  because every client of the port shares the breaker.
  An engine that only hangs on `query`, `query_sql` and row-filtered `sample` calls therefore
  does not trip it.
  `describe` reads the contract and no longer lowers the count.
- **Calls that overlap on a PostgreSQL output port no longer fail each other.** They share one
  connection, and each now waits for the one before it, so a slow statement holds up the calls
  behind it.
- **A PostgreSQL output port opens a new connection when it has lost the last one.** After a
  server restart every call failed until the gateway was restarted.
- **A PostgreSQL output port gives up connecting after 10 seconds.** It waited 130. Set
  `PGCONNECT_TIMEOUT` (seconds) to change it.
- **A `limit` too large to be a number (`1e999`) is read as no limit given.** It ended in an
  error.

### Upgrade notes

- A port whose engine is down now answers `CircuitOpen` to every tool, `describe` included,
  during the cooldown. Tune it with
  `FLUID_MCP_CIRCUIT_THRESHOLD`, `FLUID_MCP_CIRCUIT_WINDOW_SECONDS` and
  `FLUID_MCP_CIRCUIT_COOLDOWN_SECONDS`.
