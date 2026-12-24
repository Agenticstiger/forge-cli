### Fixed

- **`--strict` fails on an `--env` that is none of the contract's environments.** The missing
  overlay was a log line, so `fluid validate --env prdo --strict` checked the base contract and
  exited 0. When the contract has overlay files, or names environments in its `environments`
  block, and the name is not among them, it is a warning finding now
  (`ERR_CONTRACT_OVERLAY_MISSING`), which names the overlays that exist. `fluid bundle` records
  it, so `--strict` on the bundle fails too, and `fluid doctor --contract` lists it. A contract
  with no environments passes as before, and the log line says that `--env` changes nothing in it.
- **`--env` with the name of a platform the base contract binds to is the base.** The log said
  that the base "binds to gcp, not to 'gcp'". It is an information line now, as for `dev`.

### Upgrade notes

- `fluid validate`, `fluid test` and `fluid contract-validation` with `--env <name> --strict`, and
  `fluid ship --env <name>`, now stop for a contract that has other environments and none of that
  name, except `dev` and the base's own platform. Pass one it has, or add `overlays/<name>.yaml`.
