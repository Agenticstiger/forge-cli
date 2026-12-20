### Fixed

- **The `--json` error output masks registered values and `key=value` secrets in its fields.**
  The document `fluid` writes to stdout for a typed error (`code`, `what`, `where`, `why`, `fix`,
  `doc` and `extras`) is masked with the redactor the console uses, as the error panel is, in
  every string field and in `extras` however deep they nest.

### Upgrade notes

- A string in the `--json` error document that holds a value the process knows as a secret, or a
  `key=value` secret, reads `***REDACTED***` in its place, and so does a value in `extras` under a
  key that names a secret (`password`, `*_TOKEN`), whatever its type. A mapping key in `extras`
  that holds a secret is masked too. The other keys and values are unchanged.
