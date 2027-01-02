### Fixed

- **`fluid validate` and a run name the reader options that nothing reads.** DuckDB is given
  `source.reader.options` of a CSV source only. Those of a JSON or a Parquet source, and every one of a
  `dlt` build, did nothing, and nobody said so. Now `fluid validate` warns
  (`contract_reader_option_not_read`), and so does the run (`duckdb.reader.option_not_read`,
  `dlt.reader.option_not_read`), for contracts of every version. The data that lands is the same.

### Upgrade notes

- `fluid validate --strict` fails where a contract names such an option. Take it away: it has no effect.
