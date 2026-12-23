### Changed

- **`fluid test`, `fluid contract-validation` and `fluid diff` read a local output only where
  `fluid verify` reads it.** That is the contract's directory, its workspace with the folders it
  searches for upstream contracts, and the directories the operator lists in
  `FLUID_DUCKDB_ALLOWED_DIRS`. An output that resolves elsewhere is not read, and the message is the
  same whether or not a file is there.

### Upgrade notes

- For a contract whose local output lies elsewhere, `fluid test` and `fluid contract-validation`
  report an error, and `fluid diff` reports that it could not compare the output (exit code 2 with
  `--exit-on-drift`). `fluid verify` refuses it already. Move the output, or list its directory in
  `FLUID_DUCKDB_ALLOWED_DIRS`. The same holds for a contract that lies directly in a home or
  temporary directory: move it into a project folder.
- For a bundle, `fluid test` and `fluid contract-validation` look for a relative output in the
  project the bundle was made from, as `fluid verify` does. They look next to the bundle only when
  that project cannot be found, and say so.
