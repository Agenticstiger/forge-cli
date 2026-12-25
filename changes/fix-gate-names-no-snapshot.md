### Fixed

- **The question before a replace no longer names a snapshot that nobody takes.** For a contract the
  local provider applies, `fluid apply --mode replace` said that the table would be backed up to
  `<target>__backup_<ts>` and that `fluid rollback` could restore it. No apply makes a backup. The
  message says so for every contract, and so does the help of `--allow-data-loss`.
