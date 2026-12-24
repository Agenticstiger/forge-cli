### Added

- **`fluid profile` reads Kafka records written through a schema registry.** A topic given with
  `--source kafka:<topic>` may now hold Avro and JSON values with a schema id in front, as
  Confluent's serializers write them, beside the plain JSON objects read since 0.55.0. An Avro
  record is read with the schema its writer used, a JSON record as plain JSON, and the profile is
  the one the same rows give in a Parquet file. The registry is the one the operator names in
  `SCHEMA_REGISTRY_REST_ENDPOINT`, with `SCHEMA_REGISTRY_API_KEY` and `SCHEMA_REGISTRY_API_SECRET`
  when it wants a login. A read asks it once for each schema, for up to 100. In an Avro record, a
  `float` or `double` column can't be profiled, and neither can a list, a map or a nested record.
  Protobuf, Avro schemas that refer to other schemas or to themselves, schemas with rules, and Avro
  records with the schema id in a header are not supported yet.
