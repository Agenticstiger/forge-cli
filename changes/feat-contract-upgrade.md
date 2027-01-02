### Added

- **`fluid contract upgrade` moves a contract from FLUID 0.7.7 to the 0.8.0 preview.** It sets
  `fluidVersion`, moves the parts that an extension of Forge holds into that extension, in the
  contract, its `$ref` files and its overlays, and keeps every other byte with its comments.
  The parts are the rules about data (invariants, condition rules, life cycles, the fewest
  children of a relationship, identifier formats and shared attributes); packages, streams,
  mappings, changes of a sink and managed Flink jobs; Spark settings; Kafka topics, schema
  registries and Protobuf numbers; alerts, Airflow pools and task runners and the upkeep of
  Iceberg tables; and compute classes. An object that the move leaves empty goes with it.
  `requiredExtensions` gets the extensions without which another tool would build something
  else, and no others. Nothing is written unless the new
  files compose to the same contract, for every environment, and pass the checks of the new
  version. FLUID 0.7.7 passes over the `environments` block of a contract and 0.8.0 applies it,
  so the command says what changes with each `--env`. Without `--write` or `--out` the change
  is only shown:

      fluid contract upgrade contract.fluid.yaml            # show the change
      fluid contract upgrade contract.fluid.yaml --write    # change the files
      fluid contract upgrade contract.fluid.yaml --out new.fluid.yaml

  An environment that does not compose stops the upgrade, and so does a `$ref` file or an
  overlay that would be written and that another contract below the folder reads too. A whole
  contract beside it under a bare name (`cards.yaml` beside `loans.yaml`) is left alone and
  upgraded by a call of its own. One named `<contract>.<env>.yaml` with the same `id` is
  upgraded with the contract, and only when that is right for it by itself too; with another
  `id` it is left alone, and so are the overlays under its name.

  A contract with a part that no extension holds yet stays on 0.7.7: the command names each
  such part and writes nothing.
