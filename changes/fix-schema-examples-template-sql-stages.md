### Fixed

- **The example in each bundled contract schema passes that schema.** It declared `fluidVersion`
  `0.5.7`, which no bundled schema accepts.
- **The multi-stage SQL template teaches what it runs.** Its README described a `sql_file` key that
  no schema has, and it shipped two SQL files that nothing read. The SQL is inline in the contract,
  and the files are gone.

### Changed

- **`fluid validate` notes SQL stages declared before a stage they depend on,** and the warning of
  `fluid generate` says that a later release numbers the SQL files in dependency order.

### Upgrade notes

- A later release numbers the files of a multi-stage SQL build in dependency order. If a script
  names those files, declare the stages in dependency order now, so the names stay as they are.
