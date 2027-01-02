### Fixed

- **A whole number of a JSON source keeps its digits in a Parquet output.** Where a column has numbers of
  both signs, or one of 2^63 or more, DuckDB reads it in a type that a Parquet file does not have, and
  wrote `DOUBLE`. `9007199254740993` landed as `9007199254740992`, and no run said so. The same holds
  for the numbers in a list or an object, and with DuckDB 2.0 for a CSV column with a number of 2^63 or
  more.
  - From FLUID 0.8 on such a column lands as `BIGINT`. Where a value does not fit, the stream stops and
    nothing of it is written, also where a quality gate would put that row aside. The message names the
    column, the record and the type to declare, with which the gate gets the row.
  - Before 0.8 it lands as `DOUBLE`, as it did. Where a value loses digits, a warning
    (`duckdb.whole_numbers.rounded`) names the column, the number of rows and the type to declare.
- **An append to a Parquet file says where the file would change a new value of a declared column.** The
  column of an earlier run can be `DOUBLE`, and a new `9007199254740993` is another number there, also as
  a declared `bigint` or `decimal(38,0)`. From FLUID 0.8 on the run stops, and before that it warns.

### Upgrade notes

- In a contract of the FLUID 0.8.0 preview, a column of a JSON source with numbers of both signs is now
  `BIGINT` and no longer `DOUBLE`. An append to a Parquet file that has it as `DOUBLE` leaves that type,
  and stops where a value would change. A table in a cloud from an earlier run has the column as a
  floating-point number: declare it as `double`, or load the table anew.

### Known issues

- A column that has fractions as well is a `DOUBLE`, and a whole number above 2^53 in it is another one.
  Declare such a column as `decimal(38,9)` or as `string`.
- DuckDB itself reads a JSON column with a whole number of 2^64 or more, or below -2^63, as `DOUBLE`, and
  DuckDB 1.5 does so with a CSV column from 2^63 on. Declare such a column as `decimal(38,0)` or as
  `string`.
