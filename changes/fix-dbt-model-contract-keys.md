### Fixed

- **`--model-contracts` writes one primary key per model.** Each key column got a `primary_key`
  constraint of its own, and dbt refuses a model with two. Columns flagged as primary key make
  one constraint on the model now. Without such a flag a single unique or identifier column is the
  key, as before; several of them are several keys, so they make no primary key and keep their
  `unique` tests.
- **A primary key of several columns is tested as one.** `fluid generate transformation` gave each of
  its columns a `unique` test, which fails on a correct table. The combination is tested instead. A
  column that is also declared `unique` keeps its test.
