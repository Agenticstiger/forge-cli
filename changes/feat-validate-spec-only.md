### Added

- **`fluid validate --spec-only` checks only the rules of the FLUID specification.** The contract
  is checked against the schema of the version it names, and against nothing else: no rule of
  forge-cli about platforms or governance, no lint, no installed plugin, no dbt project beside the
  contract, no environment variable a platform check reads and no network. It ends with 0 or 1,
  and `--strict` changes nothing. Use it to ask whether a contract is right by FLUID. To build or
  apply a contract, keep running `fluid validate` without it, which still refuses what a platform
  cannot do. A `.tgz` bundle is refused with this option.
