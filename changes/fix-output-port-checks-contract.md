### Changed

- **`fluid mcp output-port` reads `dbFile` and `attach` from `binding.properties`.** No contract
  version allows them in `binding.location`, so a contract that named a DuckDB database file could be
  served but never passed `fluid validate`. `--readable-paths` holds for the new place as it did for
  the old one.

### Fixed

- **`fluid mcp output-port serve` checks the contract against its schema before it starts.** The
  schema check reads the contract with its overlay, offline, for both transports. A contract that
  fails it stops the start with each error, before a port, an engine or an audit file is opened. So does
  an `exposeId` that the contract uses twice. What stops only a build or an apply, such as a bucket
  written as an address or two builds with one connector name, does not stop the port.
- `fluid mcp output-port doctor` has the same check (`contract_valid`) and fails when the contract
  does. `list` shows the exposes as before.

### Upgrade notes

- **`fluid mcp output-port serve` refuses a contract that uses a key its `fluidVersion` does not know
  yet.** Raise `fluidVersion` to the version that has the key, and run `fluid validate` with the
  `--env` you serve with. A gateway that starts by itself would not start again, so do it before you
  upgrade.
  - `0.7.7` (preview): `relationships` in `semantics`, `audience` and `clearance` of a consumer
  - `0.7.6`: `policy.authz.rowFilters`
  - `0.7.5`: `workgroup`, `namespace` and `warehouse` in `binding.location`
  - `0.7.4`: `mcp` in an expose, and the formats `postgres_table`, `athena_table` and `glue_table` (on
    Postgres, the format `table` passes in no version: write `postgres_table`)
  - `0.7.2`: `semantics` in an expose
- **A DuckDB database file has another place in the contract.** Before:

  ```yaml
  binding:
    platform: local
    format: other
    location:
      table: loans
      dbFile: library.duckdb
  ```

  After:

  ```yaml
  binding:
    platform: local
    format: other
    location:
      table: loans
    properties:
      dbFile: library.duckdb
  ```

  Move it together with the upgrade: an earlier version does not read it in `properties`. As before, a
  relative path counts from the folder the server is started in. `attach` moves the same way; its
  files are checked against `--readable-paths` and not used yet.
- `binding.location.outputLocation` is refused too: say where Athena writes its results in the
  variable `ATHENA_OUTPUT_LOCATION`, as before.
