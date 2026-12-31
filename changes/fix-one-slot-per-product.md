### Fixed

- **Two products on one database each read their own changes.** A PostgreSQL replication
  slot serves one reader. With `engine: debezium` every connector without a slot name read
  `fluid_slot`. With `engine: kafka-connect` and Debezium's PostgreSQL connector every one
  read Debezium's `debezium`, and `source.connection.slot_name` was not used. The second
  product got its first copy and then no change, while `fluid apply` ended with 0 and the
  connector said RUNNING. On MySQL every `debezium` connector had the server id 184054, and
  two readers with one id throw each other out. A new connector now gets its own slot,
  `fluid_<product id>_<build id>_` and eight characters, or its own server id. A connector
  that exists keeps what it has. `slot_name`, `publication_name` and `server_id` in
  `source.connection` are used with both engines.
- **A `debezium` connector with a failed task is a failed run.** Kafka Connect says RUNNING
  for a connector whose task has stopped, and `fluid apply` ended with 0. Both engines now
  wait for the tasks to report, and `debezium` ends with 1 and says why the task failed.
  Where the run changed a connector, they first give Kafka Connect 10 seconds to restart its
  tasks, because it shows the earlier ones until then.
- **`fluid validate` refuses two builds that would read one replication slot of one
  database.**

### Upgrade notes

- **Breaking: `fluid apply` stops with exit code 1, and writes nothing, when another
  connector on the same Kafka Connect reads the same replication slot.** It names both. One
  of the two has had no changes since its first copy. To find it, look in Kafka Connect's log
  for `replication slot "fluid_slot" is active`: the connector that logs it is the one. Move
  that one as the message says: remove the connector and its stored position (this needs
  Kafka Connect 3.6 or later; on an older one give it a new `connector_name` and delete the
  old connector), then run `fluid apply`. It copies its tables again. The copy holds the rows
  that are there now, so a row deleted in the meantime is not reported: empty or compare the
  tables that are filled from its topics.
- **Breaking: a contract in which two builds name one replication slot of one database is
  refused by `fluid validate`, `plan` and `apply`.** Give one of them another
  `source.connection.slot_name`.
- The same contract applied to two Kafka Connect clusters that read one database needs
  another `source.connection.slot_name` for one of them, because Forge sees only the cluster
  it talks to.
- Each new connector takes a replication slot of its own. Check that `max_replication_slots`
  and `max_wal_senders` of the PostgreSQL server leave room for them.
- If a `kafka-connect` build has `source.connection.slot_name` or `publication_name`, it is
  used from now on, also by a connector that runs. A new slot does not hold the changes since
  the connector's last position. To stay where it is, remove the line before you apply.
- If you delete a connector but keep its stored position, and apply again, it is a new
  connector with a new slot. To go on where it was, name the old slot in
  `source.connection.slot_name` (`fluid_slot` for `debezium`, `debezium` for
  `kafka-connect`).
- Debezium Server (`deployment.mode: embedded`) keeps `fluid_slot` when the offsets file
  under `.fluid/` shows that it ran. If it keeps its position somewhere else, or `.fluid/`
  is not kept between runs, set `source.connection.slot_name: fluid_slot` to keep that slot.
- A replication slot that no connector reads any more keeps the database's write-ahead log
  until the disk is full. Drop it: `SELECT pg_drop_replication_slot('fluid_slot');`.
