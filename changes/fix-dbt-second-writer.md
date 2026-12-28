### Fixed

- **The generated `models/marts/schema.yml` no longer gives a dbt model the name of a table that
  only another build writes.** At a full build dbt replaces a table with the rows of its
  model. When only another build names the expose in its `outputs`, the model could still
  get the name of the declared table, and the rows of the other build were lost.
  `fluid generate transformation` now leaves the name out and says so.

### Changed

- **`fluid generate transformation` says which tables a dbt model would replace**, and
  `fluid validate` gives the same as a note: a table that another build writes, one that two
  builds write, and one that the SQL of the model itself reads. Where only the environment
  names the database or schema, as `SNOWFLAKE_DATABASE` does, it says that the model may
  build the table. Nothing is refused, because each of these can be meant.

### Upgrade notes

- **Which contract to look at:** one with two builds, where only one of them names the expose in
  its `outputs`, and a dbt project of the other one. For a BigQuery table with row filters or
  column restrictions the name was given since 0.50.3. In every release and on every
  warehouse, a dbt model that itself has the name of the table replaces it too. That still
  happens, and `fluid validate` now says it for a project that forge generates.
- **What to do:** stop the dbt runs first. If rows are missing, look whether the warehouse still
  has the older state of the table (time travel) before that ends: a build that loads only new
  rows does not bring the old ones back. For a name in `models/marts/schema.yml`, generate the
  project again with `fluid generate transformation --overwrite`, after you save your own
  changes. A model that itself has the name of the table needs another name. Then delete
  the file of the old name in `models/` too: generation deletes no file, and dbt would go on
  to build it.
- **If your dbt build is meant to write the table**, name everything that it writes in its
  `outputs`. Until then a model that had the name of the table from `schema.yml` fills a table
  of its own name, without the row filters and column restrictions of the declared one.
- The check reads the SQL as it is written. It does not see a table behind a macro, a view, a
  function or a variable, one that is read on some paths of an `{% if %}` only, or SQL that it
  cannot parse.
