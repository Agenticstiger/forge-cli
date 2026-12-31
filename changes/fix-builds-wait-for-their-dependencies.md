### Fixed

- **`fluid apply` follows `builds[].dependencies`.** It ran the builds in the order of the
  contract and read no condition, so a build ran, and wrote its table, after the build it waits
  for had failed. Now a build runs after the builds it waits for. With `condition: success`, or
  no condition, it is skipped when one of them failed or was not run: it writes nothing, an older
  table stays as it is, and the run says which build it waited for. With `completion` it runs
  when the other build has ended, with `always` it does not wait.
- **`fluid validate` notes a `buildId` that names no build, and dependencies that form a cycle.**
  Such entries are passed over when the contract is applied. The exit code stays.

### Upgrade notes

- A build with `dependencies` that ran after a failed build is now skipped. Write
  `condition: completion` where it should run all the same.
- Builds run in another order where the contract lists a build before one it waits for.
