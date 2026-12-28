### Added

- **A Snowflake build runs on the warehouse its compute class names.** Where a
  `fluid.compute.yaml` is, `fluid apply` takes the first of: `--warehouse`, the build's
  `computeClass`, the warehouse the contract names for the build (`resources.warehouse`, then
  `binding.location.warehouse`, then `binding.properties.warehouse`), the policy's
  `defaultClass`, and `COMPUTE_WH`. SQL builds get the class's statement timeouts and a
  `QUERY_TAG` of `forge:<contract id>:<env>`; dbt builds get the warehouse and the query tag.
  An apply of a bundle reads the bundle's policy, and an apply of a saved plan runs on what the
  plan records. An apply of a saved plan for another environment is refused.
- `fluid apply --warehouse NAME` runs the builds on that warehouse. A class's statement timeout
  still applies to it. For a build that names no class it also decides where the default class has
  no warehouse for the environment, and where the contract's warehouse is no plain name. A saved
  plan that was made without such an environment records no class, so no timeout is set for it.

### Changed

- With a policy file, `SNOWFLAKE_WAREHOUSE` no longer chooses a build's warehouse, and one
  build's `resources.warehouse` no longer reaches another build. An Iceberg binding's
  `location.warehouse` is not read as compute.
- A `resources.warehouse` or `binding.properties.warehouse` has to be one the policy lists for
  the environment.
- A build that names a `computeClass` with no policy file, and a plan that records no warehouse
  for a class, are refused. A plan made by 0.55.0 or earlier is not: it runs as it did, without
  the class, and a warning says so.
- A plan made where the policy cannot answer says so, and an apply of it is refused, unless only
  the environment was missing, no build names a class and `--warehouse` is given.
- A plan records the class's queued statement timeout too (`statementQueuedTimeoutSeconds`).
- A plan records no statement timeout for a dbt build (`statementTimeoutSeconds: null`), since
  no run of one sets it, and `fluid compute resolve` says so. It records a row per build: a
  build the contract names a warehouse for is left out, and so is a build whose runner applies
  no class, such as an acquisition build.

### Deprecated

- `builds[].execution.runtime.resources.warehouse` and `binding.properties.warehouse`. Name a
  `computeClass` instead. An apply warns once.

### Upgrade notes

- `fluid apply` reads a `fluid.compute.yaml` in the workspace for each Snowflake build now, also
  where the contract names no class. The file has to be valid. A build that gets the default class
  needs an environment the class has a warehouse for: pass `--env`, set `defaultEnvironment` in
  the file, or pass `--warehouse`.
- With a policy file, a `binding.location.warehouse` that Snowflake takes only in quotes, such as
  `loans-wh`, is refused. Use a name of letters, digits, `_` and `$`, name a compute class, or
  pass `--warehouse`.
- Add `snowflake.defaultClass` to `fluid.compute.yaml`: without it a build that names nothing
  runs on `COMPUTE_WH`.
- dbt applies no statement timeout of a class. Set one on the warehouse or on the user.
- A dbt profile of your own that writes a warehouse as plain text still wins; write
  `"{{ env_var('SNOWFLAKE_WAREHOUSE') }}"` to follow the class.

### Known issues

- `fluid verify`, `fluid test` and the MCP server do not choose a warehouse from the policy yet,
  so they may run on another warehouse than the build.
- `--warehouse` is recorded in dbt's run record only; a SQL build writes none.
- `fluid preview` does not choose a warehouse from the policy yet.
- An apply of a saved plan does not check again that a deprecated warehouse field is one the
  policy lists.
- `--warehouse` is not reported as unused when the apply mode runs no build.
