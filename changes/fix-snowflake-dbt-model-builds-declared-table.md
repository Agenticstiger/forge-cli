### Fixed

- **A dbt model forge generates for a Snowflake table builds the table the module declares.**
  The model was built under its own name, in the database and schema of the dbt profile, while
  the module declares the table at `binding.location` (`database`, `schema`, `table`) and puts
  its grants and policies there, so the rows went into another table. The model now takes the
  declared database and schema as its config, and the declared table as its alias where its own
  name differs. The project carries a `generate_schema_name` macro
  (`macros/fluid_generate_schema_name.sql`) that builds those models in their schema as written;
  every other node keeps dbt's own schema name.

### Upgrade notes

- Generating the dbt project of a Snowflake product refuses a table the module puts grants,
  masking policies or row filters on when:
  - its database, schema or table name is a different object quoted and unquoted. The module
    creates the name quoted, as written, and dbt writes it unquoted, which Snowflake reads in
    upper case. Write it with upper-case letters, digits, `_` and `$`, starting with a letter
    or `_` (a `{{ env.NAME }}` placeholder is left out of the check);
  - no generated model is named after it: embedded SQL is written to a model named after the
    build, a multi-stage build's to its stages, and a modelling layout names its own models.
    Name the model after the expose, or the table after the model.

  A `$NAME` in a name is refused too, since apply fills in only `{{ env.NAME }}`. A table
  without grants or policies keeps dbt's own names in these cases, with a warning.
  `fluid plan` and `fluid apply` show a notice for each name the first rule refuses, stating
  the same rule, since a dbt project generated before builds another table.
- A dbt project that defines its own `generate_schema_name` macro beside the generated one does
  not parse. Keep one of the two.
