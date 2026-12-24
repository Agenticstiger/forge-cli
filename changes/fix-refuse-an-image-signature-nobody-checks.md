### Changed

- **A contract that declares `image_signature` for its connector image is refused.** The block in
  `properties.airbyte`, `properties.kafka-connect` or `properties.debezium` had no effect until now:
  forge does not check the signature, because it does not pick what runs. An Airbyte server, a Kafka
  Connect cluster or PyAirbyte does, and Debezium Server runs as it is installed on your machine.
  `fluid validate`, `fluid plan` and `fluid apply` report it as an error, before anything is applied,
  and say who picks what runs and where signatures can be enforced.

### Upgrade notes

- **Remove `image_signature`** from the contracts that have it, and enforce signatures where they
  can be checked:
  - Airbyte server: in the registry, or by an admission policy of the cluster that runs its connectors.
    PyAirbyte offers neither: to enforce signatures, run the build on a server.
  - Kafka Connect, also with Debezium: the same for the image of the workers. It covers only the
    plugins built into that image. Check any other plugin when you install it.
  - Debezium Server on your own machine: check its signature when you install it.
- `fluid diff --baseline` accepts a baseline that still has the block, so you can compare the contract
  without it.
- `execute_airbyte_build` and `AirbyteRunner` no longer take an `image_verifier`.
