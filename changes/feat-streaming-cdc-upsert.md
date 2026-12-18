### Added

- **A change-data-capture build can apply its changes to an Iceberg table (0.7.7 preview).**
  `sink.changes: apply` on the embedded Debezium Server sink applies inserts, updates and
  deletes by the table's key, so the table holds the source's current rows and deleted rows are
  removed; `sink.changes: append` writes every change event as a row. A replay after a crash
  leaves the table as it was, since each change is applied by its key: delivery is at least
  once. The key is the source table's primary key, which the sink reads from each change event;
  each written expose marks the same columns with `semanticType: primary_key` or `identifier`,
  or `labels.constraint: primary_key`. forge cannot read the source's key before the run, so it
  does not check that the two match. The sink commits an equality delete for every key it
  writes, so a reader of the table must support equality deletes (Spark, Trino, Flink and
  DuckDB do; PyIceberg does not yet), and compaction folds them into the data files. The local
  provider's Iceberg publish, which writes through PyIceberg, refuses a table that holds them
  before it writes anything.
  `fluid validate`, and `plan`, `apply`, `diff` and `generate flink` before they
  read the contract, refuse `apply` when a table it writes has no key column, and on Kafka
  Connect, a bring-your-own Debezium build or any other engine, which would append every change.

### Upgrade notes

- On a 0.7.7 contract, an embedded Debezium Server Iceberg sink that forge-cli derives and that
  writes an expose with a key column must declare `sink.changes`: `apply` (inserts, updates and
  deletes applied by the key; deleted rows removed) or `append` (every change event a row).
  `fluid validate`, `plan`, `apply`, `diff` and `generate flink` refuse it without one, since
  appending changes to a keyed table duplicates every changed row without a word. On 0.7.7 a key
  no longer turns on, by itself, the upsert that kept deleted rows as soft deletes. A contract
  older than 0.7.7 keeps what it had and gets no new refusal.
- `streamingSink.upsertMode` on Kafka Connect is still refused, now with the reason: Apache
  Iceberg's Kafka Connect sink appends every record. Apply change events with the embedded
  Debezium Server sink and `sink.changes: apply`.
