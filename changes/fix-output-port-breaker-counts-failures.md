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
  server restart every call failed until the gateway was restarted. Now the call that finds the
  connection lost still fails, and the next one connects again.
- **A PostgreSQL output port gives up connecting after 10 seconds,** for each address of the host.
  It waited 130. Set `PGCONNECT_TIMEOUT` (seconds) to change it.
- **A `limit` too large to be a number (`1e999`) is read as no limit given.** It ended in an
  error.

### Upgrade notes

- After 5 such failures within 60 seconds a port answers `CircuitOpen` to every tool, `describe`
  included, for 30 seconds. Tune it with `FLUID_MCP_CIRCUIT_THRESHOLD`,
  `FLUID_MCP_CIRCUIT_WINDOW_SECONDS` and `FLUID_MCP_CIRCUIT_COOLDOWN_SECONDS`. A PostgreSQL port
  connects for one call at a time, so when each attempt takes longer than 15 seconds (a higher
  `PGCONNECT_TIMEOUT`, or a host with several addresses), give it a longer window.
- A PostgreSQL server that takes longer than 10 seconds to accept a connection was reached before
  and is not now. Set `PGCONNECT_TIMEOUT` to what it needs.
