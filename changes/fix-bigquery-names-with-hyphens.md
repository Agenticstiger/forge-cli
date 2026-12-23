### Fixed

- **BigQuery table names with a hyphen, a space or another script work, and so do
  domain-scoped projects such as `example.com:my-project`.** `fluid diff` failed on a
  contract with inline SQL into such a table, `fluid rollback` refused to restore it, and the
  live quality checks did not run on it. One rule now covers them all, and it takes what
  BigQuery documents for a table: Unicode letters, marks, numbers, connectors, dashes and
  spaces, up to 1,024 bytes. A backtick, a quote, a backslash, a dot, a control or an
  invisible character, `*` and `$` are refused. The SQL for other names is unchanged.
