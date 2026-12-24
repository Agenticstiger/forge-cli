### Added

- **The Open Data Product Specification 4.3 development draft, not released, can be
  exported.** It can name a FLUID contract and its build:
  `fluid odps export contract.fluid.yaml --spec odps-4.3-draft`. It is written only when it
  is asked for by that name: no default selects it (`fluid odps export` still writes Bitol's
  Open Data Product Standard unless `--spec` says otherwise), and no short form such as `4.3`
  does. The draft changes, so a document of it can stop validating.

  - `product.contract.default` names the FLUID contract (`--contract-url`) and, with
    `--build FILE --build-url URL`, the build archive and the SHA-256 of its bytes.
  - Each output has its own contract profile, whose `id` is the output's contract id, and its
    data access profile points to it. It is of type ODCS for an output named with
    `--odcs-url EXPOSE=URL`, which gives the address of that contract, and of type FLUID,
    pointing to the FLUID contract, for every other output.
  - What the specification requires and the contract does not state comes from flags
    (`--visibility`, `--product-status`, `--product-type`). Without a flag the export writes a
    default and says so.
  - `--report FILE` writes where each value comes from (`declared`, `inferred`, `supplied` or
    `default`) and what was left out, with the reason.
- **`fluid plan --odps FILE`** checks the bundle being planned against the checksum in a
  contract profile of such a document (`--odps-contract` names the profile), and stops when
  the bytes differ (`odps_contract_checksum_mismatch`).
