### Fixed

- **`fluid apply` follows `builds[].dependencies`.** It ran the builds in the order of the
  contract and read no condition, so a build ran, and wrote its table, after the build it waits
  for had failed. Now a build runs when the builds it waits for have ended and their files are
  written. With `condition: success`, or no condition, it is skipped when one of them failed or
  was not run: it writes nothing, an older table stays as it is, and the run says which build it
  waited for. With `completion` it runs when the other build has ended, with `always` it does not
  wait.
- **A plain local apply no longer reads the file of the last run.** It wrote all files after all
  builds, so a build that read the file of another one got the older rows, without a word. With a
  dependency on that build it reads the new ones.
- **`fluid validate` notes a `buildId` that names no build, and dependencies that form a cycle.**
  Such entries are passed over when the contract is applied. The exit code stays.

### Upgrade notes

- A build with `dependencies` that ran after a failed build, or after one that was not run because
  its script or its dbt project is missing, is now skipped, and the run ends with exit code 1. Write
  `condition: completion` where it should run all the same. With `--allow-skipped-builds`, a build
  that was not run holds no other one up.
- Builds run in another order where the contract lists a build before one it waits for.
- A plain local apply runs SQL builds only. Where one of them waits for a dbt or a Python build, it
  runs as before and now warns that it reads what the other build left in an earlier run.
