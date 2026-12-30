### Changed

- **Breaking: an acquisition build that masks nothing is refused, on every target.** A `dlt`,
  `meltano`, `airbyte`, `debezium` or `kafka-connect` build lands the rows as the source has
  them. When one of its outputs declares `policy.privacy.masking`, `fluid validate`, the
  commands that plan or apply, and the build itself now refuse it, for every `fluidVersion`.
  Before, only a local output of `dlt`, `meltano` or `airbyte` was refused; elsewhere the run
  got a note and exit 0, and the columns were stored unmasked. Snowflake and Databricks refused
  such an expose already and say what they said.
- **A build that can treat a column is accepted, with a note where the target gives one**:
  `properties.dlt.source_module`, a `dlt` destination or an Airbyte `connector_image` of your
  own (the last two now also for a local output), Singer `stream_maps`, and on Kafka Connect a
  setting such as `column.mask...`, `column.truncate...`, a column include or exclude list or
  `transforms`, or a connector class of your own. forge-cli does not check that the setting
  covers the declared columns: `fluid verify` checks the landed values. A Singer tap of your own
  that masks by itself is refused too, because its name does not say so: name what it does in
  `stream_maps`. `dbt`, SQL and Python builds are unchanged.

### Upgrade notes

- **Change a refused build as the last sentence of the refusal says.** Where a DuckDB
  acquisition build can read the source and fill the target, give the output such a build.
  Elsewhere, such as Postgres or a topic, keep `policy.privacy.masking` and treat the columns
  in the build, or land them with a `dlt` build and a source of your own that masks them.
- **Debezium Server (`deployment.mode: embedded`) gets no `extra_config`**, so a `column.mask`
  setting written there never reached it.
- **Look at what such a build has filled already**: those columns are there as the source has
  them. A connector that an earlier run created on Kafka Connect goes on copying until you
  change or remove it.
