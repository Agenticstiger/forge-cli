### Added

- **A bundle carries the compute policy its release was made with.** For a contract that targets
  Snowflake, `fluid bundle --format tgz` packs `fluid.compute.yaml` as it is, under the bundle's
  digest, with the warehouse names of every environment in it. `fluid plan` and `fluid validate`
  read a bundle's own copy, never the file on disk.
- `fluid plan` records, under `planDigest`, the compute class, warehouse, statement timeout and
  source of each Snowflake build (`attribution.compute` in `plan.json`). The run does not choose its
  warehouse from the class yet.

### Changed

- `fluid bundle` refuses a contract that names a compute class the policy cannot answer for, as
  `fluid validate` does. A contract that names no class is not refused: a policy file that cannot be
  used is left out of the bundle, with a warning.
- A build with no `runtime.resources`, and a `dbt-snowflake` build with no `runtime.platform`, now
  get the policy's default class in `fluid compute resolve`.

### Upgrade notes

- `fluid.compute.yaml` at a `fluid.workspace.yaml` above the contract's folder is now read only when
  both are inside the git repository the contract is in. Above the repository, or with no
  repository, it is refused: keep the workspace in a repository, or put the file beside the contract.
- With a policy file, build and apply a bundle with the same release: an older one refuses a bundle
  that holds the file.
- The policy file must have one name: a hard-linked file is not read.
