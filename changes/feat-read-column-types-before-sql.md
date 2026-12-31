### Changed

- **Breaking: `fluid generate schedule` refuses a task column whose type is not one data type.**
  A `create_table` task of Snowflake writes each column type into `CREATE TABLE`. A text with
  more behind the type, such as a second column or a `default`, went into the statement as it
  stood. The run now stops and names the task and the column. This holds for every
  `fluidVersion`.
- **A 0.8.0 column type has to read as one data type.** The 0.8.0 schema takes any text as a
  type. `fluid validate` and every command that builds or deploys refuse a text that is not one
  type, such as `int, extra int`, before anything is written, nested columns included.
  `fluid validate --spec-only` accepts it, as the specification does. A contract of 0.7 is read
  as before.

### Upgrade notes

- A `create_table` task: write one type per column, for example `NUMBER(10,2)`, and put a
  default or another clause into the statement of an `execute_sql` task.
- A 0.8.0 contract: write one type, for example `string`, `decimal(18,4)` or
  `array<struct<a:int>>`. A name of your own type is one word, or a quoted or dotted name.
