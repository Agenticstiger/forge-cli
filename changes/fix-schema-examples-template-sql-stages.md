### Fixed

- **The example in each bundled contract schema passes that schema.** It declared `fluidVersion`
  `0.5.7`, which no bundled schema accepts.
- **The multi-stage SQL template teaches what it runs.** Its README described a `sql_file` key that
  no schema has, and it shipped two SQL files that nothing read. The SQL is inline in the contract,
  and the files are gone.
