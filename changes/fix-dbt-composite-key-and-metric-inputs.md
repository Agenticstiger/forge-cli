### Fixed

- **`fluid generate dbt-tests` tests a primary key of several columns as one key.** Each of its
  columns had a `unique` test, which fails on correct rows. The file now holds one
  `fluid_unique_combination` test for the key, and its macro is written into the dbt project. When
  there is no macro folder that can be used, the file is still written, and a warning names the key
  that has no test and the reason.
- **`fluid import dbt` leaves out a metric whose inputs it cannot carry over.** An `offset_window`,
  `offset_to_grain`, `filter` or alias on an input of a metric was dropped, so last month's revenue
  became this month's. The report now names each such metric and the reason, and each metric that
  reads one of them. It also notes `join_to_timespine`, `fill_nulls_with` and `time_granularity`.

### Upgrade notes

- Import a dbt project again when its metrics use an offset, a filter or an alias on an input: a
  contract imported before holds them with another meaning, and the new import leaves them out. Run
  `fluid generate dbt-tests` again for a contract with a primary key of several columns.
