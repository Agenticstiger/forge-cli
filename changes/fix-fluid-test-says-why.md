### Fixed

- **`fluid test` says why it refuses a contract.** A contract with a `fluidVersion`, a required
  extension, a name or a part that Forge does not read ended as `contract_load_failed` with the
  advice to check the YAML syntax. It now has the code and the advice that every other command
  gives, such as `ERR_CONTRACT_VERSION_UNKNOWN`. The exit code stays 1.
