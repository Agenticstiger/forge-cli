### Fixed

- **A name that ends in `pwd` is read as a password.** In logs, `--json` output and the documents
  `fluid` writes, the value of a key such as `db_pwd`, `DB-PWD` or `dbPwd` is masked, and so is
  `dbPwd=value` in text and the argument of a log call after `db_pwd=`. The key `pwd` alone and
  `db_pwd=value` in text were masked before. Under a longer name and in text, a value that is a path
  is kept, because `PWD` and `OLD_PWD` also name a working directory.
