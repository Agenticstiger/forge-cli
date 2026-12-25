### Fixed

- **`fluid forge data-model from-source` uses the foreign keys a catalog declares.** It guessed
  every relationship from column names that end in `_id`. A declared key comes first now, also on a
  column of another name, with all its columns, and as a relationship of its own where two keys lead
  to one table. Only the other columns are still guessed, and the run names those. A key that the
  model has no place for, such as one to a table outside it, is named and gives no relationship.
- **The keys of Snowflake and BigQuery are read as they are.** Snowflake's were never read, because
  the adapter asked a view that Snowflake does not have. A BigQuery key of two columns came back as
  four pairs. One line at the end says what was not read, such as the keys a role may not see.
- **The columns of a relationship stay paired.** A model with a key of several columns had each
  side sorted by itself, so a column could point at the wrong one.
- **An entity's name stands once in an expose.** Two keys to one table gave two entities of one
  name, and dbt kept the first only. The second one bears the name of its relationship now.
- **A column keeps its catalog classification**, as the label `catalogClassification`. It describes
  the column and restricts or opens nothing: `sensitivity` and `tags` do that, and stay yours to
  set.

### Upgrade notes

- A contract forged again from BigQuery or Snowflake can have other relationships, and columns
  marked as the primary key, where the tables declare keys. A contract you already have does not
  change.
- To keep a relationship that was guessed before, write it under `semantics.relationships` of the
  expose, as the contract you have states it.
- On Snowflake a column's label becomes an object tag at the next apply, as every label does.
