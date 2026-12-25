### Added

- **A bundle carries the compute policy its release was made with.** For a contract that targets
  Snowflake, `fluid bundle --format tgz` packs `fluid.compute.yaml` as it is, under the bundle's
  digest. The file is packed as written, `description` and comments included, with the warehouse
  names of every environment in it. `fluid plan`, `fluid validate`
  and `fluid doctor --contract` read the copy a bundle carries, never the file on disk in its place.
  A copy that is no policy is refused by `plan` and reported by `validate` and `doctor`, also
  for a contract that names no class.
- `fluid plan` records, under `planDigest`, the compute class, warehouse, statement timeout and
  source of each Snowflake build (`attribution.compute` in `plan.json`). A build with no class is
  left out when the contract names a warehouse of its own, and when the policy has no default
  class. The run does not choose its warehouse from the
  class yet.

### Changed

- `fluid bundle --format tgz` refuses a contract that names a compute class the policy cannot answer for, as
  `fluid validate` does. For a Snowflake contract it also refuses, class or no class, a policy file
  at the workspace root that cannot be used. A policy above the trusted root is left out, with a
  warning, unless the contract names a class.
- A build with no `runtime.resources`, and a `dbt-snowflake` build with no `runtime.platform`, now
  get the policy's default class in `fluid compute resolve`.

### Upgrade notes

- `fluid.compute.yaml` at a `fluid.workspace.yaml` above the contract's folder is no longer read
  from everywhere. In a git repository it has to be inside that repository. With no repository (a
  container image, an unpacked archive) the workspace file has to name its root, for example
  `ref_root: .`. A workspace at the filesystem root, in a home folder (`/home/<name>` in a
  container included) or in a temp folder is never read: put the file beside the contract.
- `fluid verify --release` with a contract file compares its compute policy too, so a change to
  `fluid.compute.yaml` after sealing is a mismatch. Any byte counts, comments, other environments
  and line endings included, also for a contract that names no class. A release whose bundle carries no policy is
  compared without it, whatever the policy file says today, and verify says so.
- With a policy file, build and apply a bundle with the same release. With an older one, a release
  apply refuses a bundle that holds the file, `fluid plan` goes on, `fluid validate` warns and
  `fluid validate --strict` fails.
- A Snowflake contract beside a policy file that is invalid, too large, not a plain file or a link
  out of the workspace no longer bundles: fix or remove `fluid.compute.yaml`.
- The policy file must have one name: a hard-linked file is not read.
