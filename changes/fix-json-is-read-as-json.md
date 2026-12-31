### Fixed

- **A file source that names no `reader.format` is read by the ending of its file name.** A
  DuckDB or dlt build read such a file as a CSV, so a JSON file landed no usable row and
  `fluid apply` and `fluid verify` still ended with success. `.json`, `.ndjson` and `.jsonl` are
  now read as JSON, `.parquet` and `.pq` as Parquet, and `.csv`, `.tsv` and `.txt` as CSV. A
  `.gz`, `.zst` or `.bz2` after the ending is skipped, case does not matter, and the query of an
  http(s) address does not count. Each stream is decided on its own. With
  `source.connection.uri`, the ending of that address decides. `reader.format`, where the
  contract names it, wins.
- **A dlt build reads a JSON list as rows.** A file that is JSON, by the ending `.json` or by
  `reader: {format: json}`, and begins with `[` landed as one row with the items in a child
  table, or stopped the build where the list went over several lines. One object stays one row,
  also over several lines.
- **The run record of a dlt build of a file source says how many rows it loaded.** It said 0.
- **A name that does not say the format is warned of.** A file with no ending, or with an
  unknown one such as `.dat`, is read as a CSV as before.
- **`source.connection.format` on a file source is no longer passed over without a word.** The
  build warns that the format belongs in `source.reader.format`. Where the file name ends in a
  format that is read, the name still decides.
- **A file of which no row landed is warned of,** where the file is not empty. The build still
  succeeds. A DuckDB build says it on a full_refresh and on an incremental run that has no
  earlier position, not where the rows were rejected. A dlt build says it on a full_refresh.

### Upgrade notes

- A file whose name ends in `.avro`, `.orc` or `.xlsx`, with no `reader.format`, now stops the
  build before anything lands, where it was read as a CSV. If it holds CSV, write
  `reader: {format: csv}`.
- A file with no ending, or with an unknown one, whose source has a `connection.format` other
  than csv, tsv or txt (json or parquet, for example) and no `reader.format`, now stops the
  build before anything lands. Name the format in `source.reader.format`.
- A file that holds CSV under a JSON or Parquet name was read as a CSV. It now needs
  `reader: {format: csv}`.
- A JSON or Parquet file that had no `reader.format` is now read with its own types. Where they
  differ from the declared schema, for example a `decimal` amount in a JSON file, the first load
  stops with "source schema drift detected".
- A dlt build that named `reader: {format: json}` for a list in one line wrote its items into
  the table `_read_jsonl__value`. They are now the rows of `_read_jsonl`. The next run does not
  fill the child table.
