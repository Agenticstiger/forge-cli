### Changed

- **A contract that is valid as 0.7.6 is no longer refused by 0.7.7 for an Airflow id, an `enum`
  column type or a version.** `dagId` and `taskId` have no `maxLength` of 250, `$defs/semver` has
  no `maxLength` of 256 (the limit 0.49.0 added is gone), and an `enum(...)` list as 0.7.6 took it
  is accepted beside the level grammar. `fluid validate` warns in each place
  (`contract_old_form`), so `--strict` still fails on it. An `enum` warning means that the levels
  cannot be read, so rules on them are not checked.
