### Added

- **A Snowflake name that cannot be quoted is refused before anything is written or imported.**
  A database, schema, table, view, warehouse or external volume name, or the name of a planned
  task, stream, view, procedure or function, with a double quote, a control or format character
  (a zero-width or bidirectional override, a line separator) or more than 255 characters stops
  `fluid plan`, `fluid apply` and brownfield adoption, naming where the name is. `fluid validate`
  reports the names of the exposes.
- **A plan notice names a table, schema or database whose name differs quoted and unquoted.**
  The module creates a lower-case name quoted, as written, while a dbt build or an unquoted
  client reads the upper-case object. It is a notice only: nothing is refused or renamed.

### Upgrade notes

- A name with a double quote, a control or format character or more than 255 characters used to be
  written into the module and into the import ids as it stood. It is now refused: remove the
  character or shorten the name.
  The format characters include the zero-width joiner and non-joiner that some scripts use inside a
  word: a name with one is refused too, as a role name with one already is.
