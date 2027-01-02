### Added

- **`fluid contract upgrade` moves a contract from FLUID 0.7.7 to the 0.8.0 preview.** It sets
  `fluidVersion`, moves the parts that an extension of Forge holds into that extension, in the
  contract, its `$ref` files and its overlays, and keeps every other byte with its comments.
  Where a part cannot be moved as text, its object is written anew, or the whole file where
  that is not enough, and the command names it and each comment that was not kept.
  The parts are the rules about data (invariants, condition rules, life cycles, the fewest
  children of a relationship, identifier formats and shared attributes); packages, streams,
  mappings, changes of a sink and managed Flink jobs; Spark settings; Kafka topics, schema
  registries and Protobuf numbers; alerts, Airflow pools and task runners and the upkeep of
  Iceberg tables; compute classes; the rules for releases, the audience and clearance of a
  consumer and the masks that distort; placeholders; data profiles; and outside producers:
  every part of 0.7.7 that is a tool's. An object that the move leaves empty goes with it.
  `requiredExtensions` gets the extensions without which another tool would build something
  else, and no others; where an environment needs another list than the contract, its overlay
  file gets the whole list. Nothing is written unless the new
  files compose to the same contract, for every environment, and pass the checks of the new
  version. FLUID 0.7.7 passes over the `environments` block of a contract and 0.8.0 applies it,
  so the command says what changes with each `--env`. Without `--write` or `--out` the change
  is only shown:

      fluid contract upgrade contract.fluid.yaml            # show the change
      fluid contract upgrade contract.fluid.yaml --write    # change the files
      fluid contract upgrade contract.fluid.yaml --out new.fluid.yaml

  Forge's own files beside the contract (`fluid.workspace.yaml`, `fluid.compute.yaml`,
  `fluid.config.yaml`) are never an environment, and a file `<env>.yaml` with which the
  contract is not valid today is left alone and named.

  An environment that does not compose stops the upgrade, and so does a `$ref` file or an
  overlay that would be written and that another contract below the folder reads too. A whole
  contract beside it under a bare name (`cards.yaml` beside `loans.yaml`) is left alone and
  upgraded by a call of its own. One named `<contract>.<env>.yaml` with the same `id` is
  upgraded with the contract, and only when that is right for it by itself too; with another
  `id` it is left alone, and so are the overlays under its name.

  No environment loses a mask or a clearance by the move: where an overlay could not say the
  same afterwards, the command names the place and writes nothing. It does the same for a part
  that cannot move as it stands, such as the life cycles of two entities with one name.
