### Fixed

- **A federated git upstream is read from the branch that is its default now.** The refresh of a
  cached clone followed the branch that was the default when the clone was made. When the upstream
  made another branch its default and kept the old one, the pinned digest was compared with the
  contract on the old branch. The next refresh of an existing clone reads the right branch.

### Upgrade notes

- When a `git_registry` upstream changed its default branch, delete
  `.fluid/federation/<workspace id>.digest-cache.json` once. A digest in that file is used without a
  refresh, and it can be the one of the old branch.
