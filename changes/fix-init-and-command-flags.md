### Fixed

- **A command that Ctrl-C stops exits 130.** `fluid policy-apply`, `fluid schedule-sync` and parts of
  `fluid apply` exited 1, so `fluid ship` recorded an interrupted stage as failed. It records it as
  unknown now.
- **`fluid product-new` writes a contract that `fluid validate` accepts.** It had no expose.
- `fluid auth login azure` is no longer refused as an unknown infrastructure provider, and
  `fluid auth login gcp` no longer says that it needs `--project`.
- **`fluid init --discover` connects to Postgres and MySQL again.** It stopped before it connected,
  with "Unknown secret storage found: 'local_file'".
- **`fluid init --discover sqlite:///library.db` works.** The error listed sqlite as supported and
  refused it. The file is opened read-only and never created. A table whose name is no plain
  identifier is left out and named, since `fluid apply` cannot read it.
- `fluid init --discover`, `fluid import` and `fluid forge data-model from-source` and `from-ddl`
  leave out a table or column whose name holds a placeholder (`{{ ... }}`), and name it. In the other names and texts
  they take from a source, such as an owner, a tag or a description, the braces are written apart.
  SQL, connection settings and task arguments keep theirs, but for a `{{ env.NAME }}` in the SQL of
  a dbt metric. A logical model of your own (`--modeling-technique custom`) is used as it is.
- `fluid init --discover` no longer writes one contract over another when two table names give the
  same file name: the second gets a number.
- **`fluid init --dry-run` writes nothing, whatever the mode.** `--quickstart`, `--template`,
  `--blueprint` and `--discover` wrote their files, `--yes` ran AI mode, and `--dir` made its
  folder. Each prints what it would create.
- `fluid product-new`, `fluid init --discover` and the dbt, Airbyte, Singer, Meltano and dlt importers
  start faster: they no longer load the schema validator to read the newest schema version.

### Upgrade notes

- After an interrupted `policy-apply` or `schedule-sync` stage, `fluid ship` asks for
  `--acknowledge-inspected` before it runs that stage again, as it does for `apply`. A script that
  tests for exit code 1 after Ctrl-C has to expect 130.
- `fluid init --template`, `--quickstart` and `--yes` without an LLM refuse a product folder that is
  not empty, as `--blank` and `--blueprint` do. They wrote over the files in it. A folder that
  holds only `.git` is fine for all of them and for `fluid demo`.
- An importer plugin whose contract holds a placeholder outside SQL, a connection or a task's
  arguments gets it back written apart, so nothing fills it in.
