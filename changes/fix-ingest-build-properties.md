### Fixed

- **A dlt, Meltano or Airbyte build runs with its own properties.** In a contract with several
  builds these three engines read `properties.dlt`, `properties.meltano`, `properties.airbyte`, and
  for Meltano `properties.delivery` and `properties.quality`, from the first build, whichever build
  ran. The second build could load the first one's source. Two builds of different engines under
  the same `id`, or both without one, landed in the first one's expose; each lands in its own now.

### Upgrade notes

- **Copy shared settings to each ingest build.** A contract that has them in its first build only,
  whatever its engine, ran the later builds with them too, and does not any more. For example, a
  second Meltano build needs its own copy of the block:

  ```yaml
  builds:
    - id: ingest_loans
      engine: meltano
      properties:
        quality: {gates: [{rule: not_null, columns: [id]}]}
    - id: ingest_returns
      engine: meltano
      properties:
        quality: {gates: [{rule: not_null, columns: [id]}]}   # copy it here
  ```

  A run warns when the first build has such a block and the build of the same engine that runs has
  none.
- An ingest build without an `id` whose `outputs` name no expose is refused, as one with an `id` is.
  It landed in the first expose of the contract.
- Two builds of one of these engines with the same `id`, or both without one, no longer run: give
  each an `id` of its own.
