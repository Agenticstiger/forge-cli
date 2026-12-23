### Fixed

- **A dbt model forge generates for a Snowflake table builds the table the module declares.**
  The model was built under its own name, in the database and schema of the dbt profile, while
  the module declares the table at `binding.location` (`database`, `schema`, `table`) and puts
  its grants and policies there, so the rows went into another table. The model now takes the
  declared database, schema and table as its config: in the generated `schema.yml`, or, for the
  dimensional and Data Vault layouts, in `dbt_project.yml`. It is built as a table whatever its
  stage name reads as, since a view of the table's name would replace the table. The project
  carries a `generate_schema_name` macro (`macros/fluid_generate_schema_name.sql`) that builds
  those models in their schema as written; every other node keeps dbt's own schema name.
- **A pinned model stops before it builds when a name, as dbt fills it in, is another object
  unquoted.** A name written as `{{ env.NAME }}` is filled in only when dbt runs. When a part
  of the relation is not written with upper-case letters, digits, `_` and `$`, starting with a
  letter or `_`, the generated `generate_schema_name` stops the run as dbt parses the project,
  before it creates any schema, for the schema, and a pre-hook
  (`macros/fluid_check_declared_relation.sql`) stops the model before it builds, for the
  database and the table. The message names the part, not its value.

### Upgrade notes

- Generating the dbt project of a Snowflake product refuses a table the module puts grants,
  masking policies or row filters on, and that the build writes, when:
  - its database, schema or table name is a different object quoted and unquoted. The module
    creates the name quoted, as written, and dbt writes it unquoted, which Snowflake reads in
    upper case. Write it with upper-case letters, digits, `_` and `$`, starting with a letter
    or `_` (a `{{ env.NAME }}` placeholder is checked when dbt runs);
  - no generated model is named after it: embedded SQL is written to a model named after the
    build, a multi-stage build's to its stages, and a modelling layout names its own models.
    Name the model after the expose, or the table after the model.

  A table without grants or policies keeps dbt's own names in these cases, with a warning.
  `fluid plan --tofu` and `fluid apply` show a notice for each name the first rule refuses,
  stating the same rule, since a dbt project generated before builds another table.
- A generated model names the declared database, schema and table, so a run with another dbt
  target, such as a developer's own profile, writes the declared table too. Before, it wrote a
  table in that target's database and schema. To keep a development run apart, write the names
  in `binding.location` as `{{ env.NAME }}` placeholders, generate the project again, and set
  the variables for that run: dbt reads them each time it runs.
- A dbt project that defines its own `generate_schema_name` macro beside the generated one does
  not parse. Keep one of the two.

### Known issues

- A pinned model's database name that dbt fills in as another object unquoted is stopped by the
  pre-hook, after dbt has created the run's schemas, so an empty schema may be left in the
  database Snowflake reads that name as. No rows are written.
