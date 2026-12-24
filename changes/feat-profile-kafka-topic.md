### Added

- **`fluid profile` reads a Kafka topic.** `--source kafka:<topic>` with
  `--offsets <partition>:<start>-<end>,...` profiles the records of that range, and the profile is
  the one the same records give in a Parquet file. Each value is one JSON object. The brokers and
  the credential come from the `KAFKA_*` variables that `fluid apply --provider kafka` reads, never
  from the command line or the contract. A range names every partition and is refused, never cut,
  when the topic does not hold it. `earliest` and `latest` are looked up once, and the numbers are
  printed so the same read can be repeated. Only committed records are read. The read joins no
  consumer group, commits no offset and creates no topic. The record key is not read, and a topic
  with deletes (records without a value) can't be profiled yet. Install it with
  `pip install 'data-product-forge[kafka]'`.

### Upgrade notes

- `fluid profile` reads a `--source` that starts with `kafka:` as a topic. Give a file of such a
  name as `./kafka:...`.
- In a contract that sets `sensitiveSums: perturb`, exposes bound to one Kafka topic name are now one
  source whatever cluster or `database` each binding names, so they must be treated alike.
