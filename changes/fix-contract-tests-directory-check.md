### Changed

- **Contract-test actions read and write files in a project directory.** An action's declared
  files are opened when they are inside the working directory. A home directory, a directory
  that holds one, a system temp directory or the filesystem root does not count as one, as in
  the local provider, and the refusal says so.

### Upgrade notes

- `fluid_build.contract_tests` refuses an action's files when it runs from such a directory.
  Run it from the project's own directory, or have the operator list that directory, or a
  home or temp directory, in `FLUID_DUCKDB_ALLOWED_DIRS`. `/` cannot be listed.
