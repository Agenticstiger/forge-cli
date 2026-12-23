### Fixed

- **The circuit breaker of an MCP output port trips when the engine fails.** A failed read was
  recorded as a success, so the breaker never opened. These failures count now: a connection
  that cannot be opened, a connection lost or a server error (500, 502, 503) while a call
  runs, and any engine error of the statement `sample` runs, a timeout included. A refused
  input, a missing identity, and an error or a timeout of the caller's own statement in
  `query` or `query_sql` do not count, because every client of the port shares the breaker.
  An engine that only hangs on `query` and `query_sql` calls therefore does not trip it.
  `describe` reads the contract and no longer lowers the count.
- **Calls that overlap on a PostgreSQL output port no longer fail each other.** They share one
  connection, and each now waits for the one before it.
- **A `limit` too large to be a number (`1e999`) is brought down to the port's limit.** It
  ended in an error.

### Upgrade notes

- A port whose engine is down now answers `CircuitOpen` to every tool, `describe` included,
  during the cooldown. Tune it with
  `FLUID_MCP_CIRCUIT_THRESHOLD`, `FLUID_MCP_CIRCUIT_WINDOW_SECONDS` and
  `FLUID_MCP_CIRCUIT_COOLDOWN_SECONDS`.
