### Known issues

- The known issues of 0.57.0 hold here too, except the ones this version repairs: a list of allowed
  values with `|`, a DuckDB build whose stream is a file in a folder, and `fluid test` on Snowflake
  and in another AWS region.
- **A CSV or JSON file is read with the types that DuckDB guesses, not with those the contract
  declares.** The first load then stops with "source schema drift detected" for a decimal amount, for a
  postal code declared `string` in a CSV, and for a column declared `double` whose values are all whole
  numbers. 0.57.0 does this too. Declare the amount as `double`, which works as long as one value has a
  decimal point. For a CSV you can also read every column as text, with
  `reader.options.all_varchar: true`, and declare each one as `string`. A CSV of a contract of the
  FLUID 0.8.0 preview is read with the declared types, a JSON file is not yet.
- **A JSON file is read as a CSV when the source names no `reader.format`.** No usable row lands, and
  `fluid apply` and `fluid verify` exit with 0. `fluid test` and `fluid verify --strict` fail. 0.57.0
  does this too. Write `reader: {format: json}`, or `ndjson` for one document in each line.
- **A `dlt` build that names no `dataset_name` lands its rows in the dataset `fluid_acquire`, in a table
  named after dlt's resource,** not in the table its output names, and `fluid apply`, `fluid verify`
  and `fluid test` end with success. 0.57.0 does this too. Name the dataset in
  `properties.dlt.dataset_name` and give the resource of your `source_module` the name of the table.
- **`fluid test` runs no quality rule on AWS (Athena).** For a contract of FLUID 0.7 such a rule fails
  as "not executed", for one of the 0.8.0 preview it is "not checked".
- **A DuckDB build with several streams writes a stream with an absolute path beside its source,** not
  into `out/`. 0.57.0 does this too. Name the file relative to the contract, or give it a build of its
  own.
- **A DuckDB build that names `source.connection.uri` and several streams reads that one file for each
  stream.** 0.57.0 does this too. Name the files in `streams` and leave `uri` out, or give each file a
  build of its own.
