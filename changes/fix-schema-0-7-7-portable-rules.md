### Fixed

- **The 0.7.7 preview schema loads in JavaScript validators.** The column `type` pattern no
  longer uses `(?i)` or escaped quotes, which ECMA-262 does not take, so ajv and editors built
  on it can compile the schema. The accepted types are the same.
- **A 0.7.7 build with no `pattern` is checked as `hybrid-reference` only.** It was checked
  against every build pattern at once, so one that had `properties` never validated.
- **A 0.7.7 Airflow task is checked against its own rule only.** A task that gave `type` without
  `operator`, or `operator` without `type`, had to meet the rules for `fluid_execute`, `bash` and
  `python` tasks at once.
