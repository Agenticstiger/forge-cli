### Changed

- **Breaking: a DuckDB build with `quality.onError: abort_run` now stops.** When a record fails a
  gate of severity `error`, the run fails before the table is written, the position does not move
  and no dead-letter file is made. Before, the record went to the dead-letter file and the run
  ended with exit 0. To keep a run that goes on, set `onError: route_to_dlq`. A partitioned table
  and an object store are written without a temporary file: a failing record that arrives in the
  source during the write fails the run after the other records are written. The position does not
  move, so in `incremental_append` the next run adds them a second time: delete the files the
  failed run wrote first. The message says so.
- **Breaking: `delivery.dlq.enabled: false` is now read by a DuckDB build.** With the queue
  switched off, a record that fails a gate of severity `error` stops the run as `abort_run` does,
  also with `onError: route_to_dlq`. Before, the setting did nothing and the record went to the
  dead-letter file. To keep the dead-letter file, remove the setting. To go on without it, set
  `onError: best_effort`: the failing records are then dropped, and the run says how many.
- **Breaking: a gate of severity `info` or `warn` no longer keeps a record out of the table.** The
  record is stored, and the run says how many records failed each gate, in the log and in the run
  record.
  Before, such a record went to the dead-letter file. To keep it out of the table, set the gate's
  severity to `error`. A record that lands now can fail a later step that never saw it, such as a
  missing value in a column that is a required partition key.

- **A contract of FLUID 0.7.7 or later whose `quality` names no `onError` follows FLUID's own
  default, `route_to_dlq`.** A record that fails a gate of severity `error` goes to the dead-letter
  file and a DuckDB run goes on. A contract of 0.7.1 to 0.7.6 keeps its result: both files are
  written, then the run fails. Name `onError` to have the same in every version.

### Added

- **A DuckDB build says which quality gates it does not check**, such as `unique`, `freshness` and
  `row_count_anomaly`: as a note in `fluid validate` and as a warning in `fluid apply`. The run
  goes on as before.
