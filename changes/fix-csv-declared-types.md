### Fixed

- **A DuckDB build of a FLUID 0.8.0 contract reads a CSV file with the column types the
  contract declares.** The types were guessed from the first rows, so a `decimal(12,2)` column,
  or a whole number declared `double`, stopped the first load with "source schema drift
  detected", or landed as `DOUBLE` under `schemaPolicy: evolve_all`. Text keeps a leading zero.
  A decimal with more places than declared is rounded, as databases do. Where a column is
  declared `integer` or `bigint`, the build reads the file one time more, to see that no number
  in it has a fraction.
- **A value that does not fit stops the stream with a message that holds no data.** Nothing is
  written and the position does not move. The message names the file, the line, the column and
  the declared type.
- **A reader option that is a list or a mapping, such as `types`, is named in a warning** for
  a contract of 0.8.0. It never reached the CSV reader: declare the types in `contract.schema`.

### Upgrade notes

- **Breaking: in a contract of the FLUID 0.8.0 preview, `integer` now lands as `INTEGER` and
  not `BIGINT`.** A value beyond it stops the load: declare `bigint`. A number with a fraction
  in such a column stops the load too, where the column landed as `DOUBLE` or the number was
  rounded before. So does any other value that does not fit its declared type, also under
  `evolve_all`. A contract of 0.7 reads as before.
