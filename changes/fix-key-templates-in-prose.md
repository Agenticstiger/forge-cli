### Fixed

- **`fluid validate` no longer reads a key template in a description as a placeholder.** In
  `EDG-<site_id>-<yyyymmdd>` the slots sit against literal text, so they describe how the column's
  values are built, and `--strict` no longer fails such a contract with
  `contract_placeholder_value`. A template needs literal text next to a slot, joined by letters,
  digits, `-`, `_` or `.`; quotes, brackets and stops around it do not count. Only prose is read
  this way: a `description`, `businessDefinition`, `doc` or `docMd`. A bare
  `<site_id>-<yyyymmdd>`, `<your-team>`, `https://<your-host>/api` and `key=<value>` are still
  reported, and so is a slot joined to text in any other field, such as `<your-bucket>-prod`.
