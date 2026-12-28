### Fixed

- **Two builds of one contract no longer take over each other's Kafka Connect connectors.** The
  default connector name comes from the product, so two `kafka-connect` or `debezium` builds led to
  the same connector, and the build that ran last replaced the other's without a word. `fluid
  validate`, `fluid plan` and `fluid apply` now refuse two builds that lead to one connector name on
  one Kafka Connect cluster, and two Debezium builds with one `server_name` there. A value written
  as `{{ env.X }}` is compared as what it stands for where the variable is set.

### Upgrade notes

- A contract with two or more such builds and no names of their own is now refused. The connector
  that runs is the one of the build that ran last: leave that build as it is, so its connector
  keeps its name. Set `connector_name` on the other build, and for Debezium also `server_name`.
  Two `debezium` builds that read one database also need a reader each there: set
  `source.connection.slot_name` (PostgreSQL) or `source.connection.server_id` (MySQL) on the other
  too. Its stream has not been running, and starts with its next run. One build in a contract keeps
  its default name.
- Two `debezium` builds with a `connector_name` each but one `server_name` can both be running: they
  share the prefix of their topics. Set another `server_name` on one of them. It then writes into
  topics with the new prefix, and Debezium probably takes a new snapshot of its tables: move the
  readers of its topics to the new ones.
