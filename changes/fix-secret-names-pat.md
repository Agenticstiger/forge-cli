### Fixed

- **A name that ends in a PAT word is treated as a credential name.** `PAT` is now a whole word
  of a credential name, as `PASS` and `PW` are (`GITHUB_PAT`, `SNOWFLAKE_PAT`,
  `AZURE_DEVOPS_EXT_PAT`), as the `--*-pat` flags and the `_PAT` credential suffix already read
  it. A contract's `{{ env.GITHUB_PAT }}` is left as written where a rendered contract is written
  to files, state or catalogs, as `{{ env.GITHUB_TOKEN }}` is, and `GITHUB_PAT=...` in output is
  masked. A name that only holds the letters inside a word (`PATH`, `PATTERN`, `SPATIAL`) is not
  read so. A reader that signs in with the value (a connection's password field) still gets it.
- **`NAME=value` in output reads every short credential word.** The text rule reads `PASS`,
  `PAT`, `PW` and `SALT` as the name rule does (`DB_PASS=...`, `X_PW=...`, `X_SALT=...` and their
  JSON and camelCase forms), each as the end of a name (`DB_PASS`, `dbPass`, `DB-PASS`,
  `datasource.pass`): alone a short word is ordinary text, such as dbt's `PASS=5` summary, and
  `BYPASS`, `COMPASS` and `DISPATCH` stay as written. The word lists of the export and import
  filters and of the Snowflake log filter read `PAT` too.
- **A process's own `*_PAT` variable is a known value.** The environment read at the start of a
  command takes `_PAT` as a credential suffix, as it takes `_TOKEN` and `_PASSWORD`: the value of
  `GITHUB_PAT` is masked wherever it appears in output. `PATH` and `CLASSPATH` are not read so.

### Upgrade notes

- A label, metadata or argument key with `PAT` as a word (`github_pat`) is left out of exported
  and published documents and masked in imported arguments, as one with `PASS` is.

- A contract field written as `{{ env.<NAME>_PAT }}`, or with `PAT` as a word of the name, is no
  longer filled in on the paths that leave a credential-named placeholder as written (the
  OpenTofu module, the table comment, a published catalog document): it stays as written there,
  with a warning naming it, as `{{ env.<NAME>_TOKEN }}` does. Write such a value where the
  provider reads its credentials, or name the variable outside the credential words.
