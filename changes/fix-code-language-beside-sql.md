### Fixed

- **A build whose `properties.language` is `python`, `pyspark`, `scala` or `r` is no longer run as
  SQL.** The text of `properties.sql` ran on DuckDB or Snowflake whatever the language said.
  A `fluid apply` that would run the build now exits 1, names the build and the language, and
  says how to declare the job. `fluid plan` does the same for a build that writes a local expose.
  Builds that forge's Spark runner, Flink or Databricks runs are unchanged.
- **The project templates `etl_pipeline` and `ml_pipeline` declare a Python build that can run.**
  They wrote `language: python` beside a comment as SQL, and an apply failed with an error about
  that SQL. The build now names `src/main.py`, the script to write, and its description says so.
  Until the script is there, `--mode amend-and-build` exits 1 and names the path.

### Upgrade notes

- In a project made from `etl_pipeline` or `ml_pipeline`, change the build to
  `pattern: hybrid-reference`, `repository: ./src` and `properties: {model: main}`, and write
  `src/main.py`. If the text in `properties.sql` is SQL, remove `properties.language` instead.
