### Fixed

- **`fluid diff`, `fluid rollback` and the live quality checks take the names BigQuery
  takes:** a table with a hyphen, a space or another script in its name, and a
  domain-scoped project such as `example.com:my-project`. `fluid diff` failed on a contract
  with inline SQL into such a table, `fluid rollback` refused to restore it, and the live
  quality checks did not run on it. One rule now holds what BigQuery documents for a table
  name: Unicode letters, marks, numbers, connectors, dashes and spaces, up to 1,024 bytes.
  `fluid rollback` and the live quality checks refuse any other name (a backtick, a quote, a
  backslash, a dot, a control or a format character, `*` and `$`); the plan of a SQL build that
  adds rows quotes it. The SQL for names that were accepted before is unchanged.
- `fluid rollback` prints a character that is not printable as `?` in the names it lists, and no
  longer wraps those lines.
