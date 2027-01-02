### Fixed

- **A DuckDB build no longer loses what comes late in its source without a word.** DuckDB takes the types
  of a file from its first 20,480 rows or records, and those of several JSON files from the first 32.
  The columns of several CSV files, and the columns and types of several Parquet files, are those of
  the first one. What came after that was changed or left out, and the run ended with success. Now it
  lands, in contracts of every version:
  - **Numbers.** `3.7` after whole numbers was `4`. In a full refresh the column now lands as `DOUBLE`,
    as it does when the fraction is in the first rows. In a CSV file `007` and `+41791234567` lost the
    nought and the plus sign. Now they keep them, and the column is a text, unless the contract
    declares a number. An append to a CSV output writes each number as it is.
  - **Fields.** A field of a JSON record, or of an object in it, that first comes or first has a value
    late was left out or null in every incremental load, and in a full refresh beside a column with two
    kinds of values. In one file it stopped the load. It still does where another column of that file
    gets another type too.
  - **Columns and types of later files.** A column that only a later CSV or Parquet file has was left
    out, and so was a field of an object in Parquet files. A `3.7` in a later Parquet file was `4` where
    the first file has whole numbers. In a new column of CSV files that the contract does not declare, a
    date lands as text where it is not written as `2026-01-05`, because each file can write it in
    another way.
  - **New columns in an incremental load.** Before FLUID 0.8 it adds one that the contract declares. Any
    other is left out as before, and the warning below names it, because a later run or a later contract
    can bring another type for it. The same holds for a column without a value in the first records, and
    for a field that only a later record adds to an object that the contract does not declare. With
    DuckDB 1.5 a single file with such a field ended the load. Now it lands without the field.
  - **Quotes.** Where no text of the first 20,480 rows of a CSV file is in quotes, a later one landed
    with its quotes, and a comma in it ended the load.
- **What a load cannot take is named with its column, and with a way out.** From FLUID 0.8 on the stream
  stops and nothing of it is written. Before 0.8 it lands as it did, and a warning
  (`duckdb.late_values.left_out`) says so. This is:
  - a column with a cursor, a mask, a partition or a check. Another type would give a masked value
    another hash, and a folder another name;
  - a value that needs any other type, such as the time in a CSV column of dates, where
    `2026-01-05 10:00:00` landed as `2026-01-05`;
  - in an incremental load, what does not fit the table. Its columns keep their types, and the rows of
    earlier runs stay as they are. The whole source counts, also rows behind the position;
  - more than 200 new keys in a JSON record, or in an object of it. So many keys are data, and as
    columns they need gigabytes. Declare the object as `json`;
  - a source that DuckDB cannot read to its end, such as an address that fails twice in a row.
- **From FLUID 0.8 on a declared column lands as declared in every stream of CSV, JSON and SQLite, or the
  stream stops.** Only the first stream was held to it, and none under `schemaPolicy: evolve_all`.
  There a declared date with a word in it landed as text. In a CSV or JSON file a later text that holds
  more than its declared `date`, `time` or `timestamp` keeps, such as a time of day or an offset, now
  stops the stream too.
- **A JSON column takes every later value in an append.** Where a Parquet file has a column, or a field
  of an object, with nulls, empty lists or values of two kinds only, DuckDB writes it as JSON. A later
  text then ended every further load. Now it lands as JSON beside the values that are there.
  - From FLUID 0.8 on such a column stays JSON. One that the contract declares and that has no value yet
    gets its declared type.
  - Before 0.8 the column gets the type that it always got, and is written as JSON only where the load
    ended so far.
- **A load that lost a late field without a word says so.** With DuckDB 1.5 this was so where the
  contract declares a column of objects or lists as `string`, and in CSV files where only the declared
  type can read a column. From FLUID 0.8 on such a load stops, and before that the warning
  `later_values_not_checked` names the stream.
- **A JSON column that is declared as `string` or `json` holds every kind of value.** Where the first
  20,480 records had numbers, a later text, an object or `true` stopped the load, whatever the contract
  declared.
- **A contract of FLUID 0.8 that declares one column lands JSON records whose keys change.** DuckDB took
  the whole record for the value of that column, and the run stopped.

### Upgrade notes

- A column that landed with rounded numbers can now have the type `DOUBLE` or text, and an output can
  have a column more, which only a later file or record brings. Such a column has no mask, unless the
  contract names one for it.
- In a masked CSV column, a text in quotes that comes late is now hashed without its quotes, so its hash
  is another one than before.
- In a contract of the FLUID 0.8.0 preview, a stream can now stop that ended with success. The message
  names the column and what helps.
- A CSV source is read up to two more times and a JSON source once more, and some more times where
  something comes late. An http(s) source is then fetched as often.

### Known issues

- A column that has fractions in its first rows is a `DOUBLE`, and a whole number above 2^53 in it is
  another one. Declare such a column as `decimal(38,9)` or as `string`.
- In a CSV column of `true` and `false`, a later `1`, `yes`, `n` or `t` is one of them too. Declare the
  column as `string` where that matters.
- With the reader options `ignore_errors`, `store_rejects` or `strict_mode: false` DuckDB cuts a late text
  in quotes that holds the delimiter, or leaves its row out. In a CSV file of one column, such a text
  with a line end in it is two rows.
- Before FLUID 0.8, in a column that is declared as `timestamp` and has dates only in the first rows, the
  offset of a later text is dropped.
- A build with SQL, `fluid test`, `fluid mask` and the MCP server still read a CSV or Parquet file with
  the types and columns that DuckDB takes from its start. In the SQL, name the type in the read, such
  as `read_csv('in/*.csv', types = {'amount': 'DOUBLE'})`.
- In a CSV column of numbers with fractions, a late `007` is still `7.0`.
- A Parquet column is compared with its declared type in the first stream only, and not under
  `schemaPolicy: evolve_all`.
