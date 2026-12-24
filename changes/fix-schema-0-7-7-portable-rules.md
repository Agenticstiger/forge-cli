### Fixed

- **Every pattern of the 0.7.7 preview schema is now a valid ECMA-262 expression.** The column
  `type` pattern no longer uses `(?i)` or escaped quotes, so a JavaScript validator can compile
  it. The accepted types are the same. ajv still needs `strict: false` and `validateFormats:
  false` (or `ajv-formats`) for this schema, as before.
- **A 0.7.7 build with no `pattern` is checked as `hybrid-reference` only.** It was checked
  against every build pattern at once, so one that had `properties` never validated. `fluid
  verify`, artifact generation and the path of a shared dbt project still look for the pattern by
  name: write `pattern: hybrid-reference` for those.
- **A 0.7.7 Airflow task is checked against its own rule only.** A task that gave `type` without
  `operator`, or `operator` without `type`, had to meet the rules for `fluid_execute`, `bash` and
  `python` tasks at once.
