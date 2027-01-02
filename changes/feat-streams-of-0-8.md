### Added

- **A FLUID 0.8.0 contract has streams, Spark settings and Kafka topics again, in three more
  extensions of Forge.** `io.github.agenticstiger.forge.streams` holds a build's `package`,
  `stream`, `mapping`, `changes` of its sink and `flinkManagement` of a managed Flink job;
  `io.github.agenticstiger.forge.spark` holds the Spark settings as `parameters`; and
  `io.github.agenticstiger.forge.kafka` holds the `topic` and `registry` of a binding and the
  `protobuf` number of a column. `fluid validate`, `plan`, `apply`, `verify` and `generate`
  read them as they read those of 0.7.7. An excerpt, without the parts that stay as they are:

  ```yaml
  fluidVersion: 0.8.0-preview.1
  requiredExtensions: [io.github.agenticstiger.forge.streams]
  builds:
    - id: ingest-orders
      engine: flink
      pattern: embedded-logic
      outputs: [orders]
      extensions:
        io.github.agenticstiger.forge.streams:
          flinkManagement: operator
          stream:
            kind: kafka
            topic: orders
            format: json
            schema: [{name: order_id, type: string, required: true}]
      # properties.parameters.flink: the source and deployment of the job, as in 0.7.7
  exposes:
    - exposeId: order_events
      binding:
        platform: kafka
        format: kafka_topic
        location: {topic: order-events}
        extensions:
          io.github.agenticstiger.forge.kafka:
            topic: {partitions: 3, key: [order_id]}
  ```

- **`requiredExtensions` lists the streams extension** when a build has a `package`, a
  `stream`, a `mapping`, `changes: apply` or `flinkManagement`: a tool without it would build
  something else. A contract that leaves it out is refused, and `fluid validate` says which
  name to add. The Spark and Kafka extensions need no entry.

- **An entry of `environments` may change a topic and its registry**, one setting at a time.
  The whole is checked once the environment is applied.

- **A 0.8.0 contract that writes one of these parts at its place of 0.7.7 is told where it
  stands now**, as a JSON Pointer. A Debezium sink that writes a table with a key says what it
  does with changes, as in 0.7.7, in the streams extension.

- **`fluid diff --baseline` grades a change of a stream as in 0.7.7** and names the place in the
  extension.

### Changed

- **Managed Flink checks a `valid_values` rule of a 0.8.0 contract against what its column
  says**: the levels of an `enum` type and the column's `enum`, `regex` and `range` rules.

- **A 0.8.0 Flink build that sets the managed lane up and has no `flinkManagement` is
  refused** by `fluid validate`, `plan`, `apply` and `generate flink`: nothing would run the job.
  A job that somebody else runs takes those settings out of `parameters.flink`.

### Upgrade notes

- A 0.8.0 contract may now list `io.github.agenticstiger.forge.streams` in
  `requiredExtensions`. Versions before this one refuse such a contract.
