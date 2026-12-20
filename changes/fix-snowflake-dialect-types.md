### Fixed

- **A Snowflake table types the schema's dialect spellings as the Snowflake types they name.**
  `mediumint`, `longint`, `bigserial` and `year` were written as VARCHAR and are now
  NUMBER(38,0); `datetime2`, `smalldatetime` and `timestampntz` are TIMESTAMP_NTZ; `row` is
  OBJECT, `super` VARIANT, `bytea`, `raw` and `blob` BINARY, and `geom` and `point` GEOMETRY.
  The Snowflake module and a generated dbt project for Snowflake type them alike.
- **A column type Snowflake has no type for is refused, not written as VARCHAR.** For
  `bignumeric`, `bit`, `interval` and `hll`, `fluid validate`, `generate iac` and `apply` refuse
  a Snowflake table, and `fluid validate` refuses a dbt build on Snowflake. The message names a
  type that holds the values: `boolean` or `binary` for a bit, two columns or a number of
  seconds for an interval, `decimal(38,s)` for a bignumeric whose values fit in 38 digits.
- **A length or a fractional-second count a Snowflake type cannot take is refused.** A VARCHAR
  takes a length from 1 to 134217728, a BINARY from 1 to 67108864, and TIME and the TIMESTAMP
  types from 0 to 9 fractional-second digits. A longer length went into the table's DDL and
  failed at apply; `time(12)`, `varchar(0)` and an argument not written in digits were dropped
  without a word. The message names Snowflake's limit. A dbt model for Snowflake refuses the
  same arguments.
- **`fluid verify` and the apply's column drift report compare a declared type as the
  Snowflake type forge writes for it.** A table forge made from `int64`, `uuid`, `struct` or
  another alias spelling was reported as a type mismatch.
- **A type name written with more than one space or a tab between its words maps as the
  single-spaced name does,** on every adapter: `double  precision` is a double and
  `timestamp  with time zone(3)` a zoned timestamp. The schema admits both; they fell to the
  catch-all type before.

### Upgrade notes

- **forge does not convert an existing column.** A Snowflake table made before this release
  holds a VARCHAR column where the contract declares `mediumint`, `longint`, `bigserial`,
  `year`, `datetime2`, `smalldatetime`, `timestampntz`, `row`, `super`, `bytea`, `raw`, `blob`,
  `geom` or `point`. `fluid apply` plans no change for it, because the module leaves a table's
  columns to what builds into it, and names the column as drift. `fluid verify` reports a type
  mismatch, and `fluid verify --strict` fails on it. To give the column its new type, recreate
  it as a data migration you run: add a column of the new type, copy the values into it, drop
  the old column and rename the new one, or recreate the table.
- `fluid validate`, `generate iac` and `apply` refuse, for a Snowflake table, declarations they
  wrote before: `bignumeric`, `bit`, `interval` and `hll` (declare the type the message names),
  and a length or a fractional-second count outside Snowflake's limits or not written in digits
  (`varchar(0)`, `varchar(200000000)`, `time(12)`, `varchar(abc)`). `varchar(max)` is still the
  bare VARCHAR. `nvarchar2`, which the schema does not admit, is refused on Snowflake too: it
  was written as VARCHAR.
- On a Snowflake Iceberg table, `super`, `row`, `geom` and `point` are refused, as `variant`,
  `object` and `geometry` are: they were written as text columns before.
