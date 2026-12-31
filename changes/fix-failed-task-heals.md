### Fixed

- **A second `fluid apply` restarts what failed on Kafka Connect.** Kafka Connect leaves the
  task of a connector whose settings did not change as it is. After the cause was repaired,
  for example on a PostgreSQL server with no replication slot left, `fluid apply` still
  ended with 1 until somebody restarted the task by hand. With `engine: debezium` and
  `engine: kafka-connect`, `fluid apply` now restarts a failed connector or task once and
  waits for it. A run that ends well after that warns, because what failed once can fail
  again, and its run record names the connector and the reason under `restarted`. A paused
  or stopped connector is left alone.
- **A failed task says why, with both engines.** `engine: kafka-connect` printed
  `(no error message captured)`, and `engine: debezium` the first line of the error, which
  often names only the step that failed. Both now print that line and the cause at the end
  of Kafka Connect's trace, for the source and for the sink. A position that Debezium prints
  whole in the middle of its message is shown as `[...]`, so the words after it are read too.
- **No password of a connector's settings stays in a trace** that `engine: kafka-connect`
  keeps in the run record or prints.
