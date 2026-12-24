### Fixed

- **A native Spark build takes a `json` column.** The table holds it as `string`, as `fluid validate`
  says for a Glue table, and the job now writes it as one. The same holds for `jsonb`, `variant`,
  `super`, `time`, `interval` and `bignumeric`. `fluid generate artifacts` prints the finding of
  `fluid validate`.
- **In a stream of JSON records such a field of the record's value is read as its JSON text:** an
  object, an array or a number as Spark writes it out again, and a JSON string without its quotes.
  Spark keeps about 17 digits of a number with a fraction there, so a `bignumeric` field of the
  records is still refused; send it as a JSON string and declare it `string`. These types are still
  refused in a record's key, in an Avro record, and inside a struct, an array or a map.
