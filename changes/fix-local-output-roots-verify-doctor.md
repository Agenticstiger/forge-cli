### Changed

- **`fluid verify` asks where the landed file of a local Iceberg output lies before it looks for
  it.** A file the contract may not declare is refused with the same message whether or not it is
  there, as for any other local output. For every local output it opens the path it asked about.
- **`fluid verify` checks no other file than the output.** DuckDB takes `*`, `?` and `[` in a path for
  a pattern. With a `loans1.csv` beside the output `loans[1].csv`, `fluid verify` checked
  `loans1.csv`. It now reports that it could not read the output, as `fluid test` does.
- **`fluid mcp output-port doctor` reads files only where `serve` may read them.** By default that is
  the directory of the contract. `--readable-paths` names other directories, as for `serve`. When
  `serve` or `doctor` refuses a path that is a link, the message names the path as declared, not
  where the link leads.

### Upgrade notes

- `fluid verify` reads a declared path such as `drafts/../out/loans.csv` at `out/loans.csv`, also when
  there is no folder `drafts`. It reported the file as not found.
- `fluid mcp output-port doctor` reports a failure when the file of the output it is asked about
  lies outside the directory of the contract; `serve` refuses to read it already. Pass the
  `--readable-paths` that `serve` gets.
