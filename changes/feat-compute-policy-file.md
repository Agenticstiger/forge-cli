### Added

- **A compute policy file.** `fluid.compute.yaml` at the workspace root maps compute classes to
  Snowflake warehouses, one warehouse per environment, and can set a statement timeout and the
  limits a warehouse of the class may have. A build names a class with
  `builds[].execution.runtime.resources.computeClass`. The file is read as the input it is: only
  the one at the workspace root, a link that leads out of the workspace is refused, only a regular
  file of at most 256 KB, parsed with the bounded YAML loader (no key twice, few aliases) and
  checked against `compute-policy-1.json` before any value is read.
- `fluid compute classes` lists the classes the policy defines and the warehouse of each
  environment, and `fluid compute resolve <contract>` says which class each Snowflake build names
  (else the policy's default) and what it is in an environment. Both take `--env` and `--json` and
  change nothing.
- `fluid validate` checks the classes a contract names: a class the policy does not define (with
  the ones it does), an environment a class has no warehouse for, a class on a build that does not
  run on Snowflake, a build that sets both `computeClass` and `warehouse`, and a class with no
  policy file. A contract that names no class reads no file.
- The 0.7.7 schema documents `computeClass` under a build's `runtime.resources`.
- `fluid plan` and `fluid apply` print a note for each Snowflake build that names a class: the class
  is checked by `fluid validate` but not applied yet, and the build's warehouse still comes from its
  other settings.

### Upgrade notes

- Nothing changes for a contract that names no class. A build still runs on the warehouse its
  settings name: the policy only answers the two commands and `fluid validate` for now.
