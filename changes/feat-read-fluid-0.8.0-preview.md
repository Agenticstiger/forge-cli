### Added

- **Forge reads FLUID 0.8.0-preview.1 when a contract names it.** Set
  `fluidVersion: 0.8.0-preview.1` to try it. A preview can still change, so it is not for
  production. The default stays 0.7.6, and contracts of FLUID 0.7 work as before.
  Only the newest preview is read: a contract that names an earlier one is told which
  version to set.
- **The parts of 0.7.7 that are tools are not part of 0.8.0.** Among them are Spark
  settings and packages, Kafka streams and topic settings, the schema registry, record
  mapping, the upkeep of Iceberg tables, alerts, Airflow pools and the task runner,
  managed Flink, invariants and exposure profiles. They come back as extensions of
  Forge, which this version does not read yet. A 0.8.0 contract that writes one at its
  old place stops before anything runs, and the message names the place. Keep such a
  contract on `fluidVersion: 0.7.7`. The same holds for a Debezium sink that writes a
  table with a key, which needs `sink.changes`, and for a Kafka topic that
  `fluid apply` should create, which needs its settings.
- **A 0.8.0 contract may name a nested column type of its own, and may leave
  `required` out on the key of a map.** A map key is never missing there. A platform
  that does not know a type says so when the product is planned or applied.
- **The digest of a loaded 0.8.0 contract is taken from the contract as written**, so a
  `build`, which Forge reads as `builds`, is not rewritten first. This is
  `LoadedContract.digest` of the Python API.

### Changed

- **No schema of FLUID 0.8 or later is downloaded or read from the download cache.**
  For such a version that this package does not bundle, `fluid validate` says that it
  does not know it: upgrade data-product-forge. Contracts of FLUID 0.7 download as before.
- **`fluid forge` offers the newest stable FLUID version as its default.** The
  advanced options offered the newest bundled one, which was a preview.
