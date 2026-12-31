### Added

- **`fluid validate` gives three separate results for a contract of FLUID 0.8.0.** *Not valid*
  is the schema's result, as before. *Not consistent* is an error for what the schema cannot
  state: two outputs or two builds with one id, a build that names an output the contract does
  not have, a required extension that nothing uses, and an extension that stands in for a
  missing contract or `sql` without being required. *Advice* is about a contract that is valid,
  such as the name of a law that nobody registered (`GDRP`, did you mean `GDPR`?) or a secret
  written into the contract. Advice changes neither the result nor the exit code, also not with
  `--strict`. 0.8.0 takes a password written in `connection.password`, which 0.7.7 refuses: it
  is advice now, and `plan`, `apply`, `generate`, `publish` and the other commands that act
  print that advice once as a warning. Name the secret with `secretRef`. Text output shows each
  result in its own list. When FLUID accepts the contract and only Forge refuses it, for a
  platform it does not know for example, the first line says so. `--format json` adds
  `consistency` and `advice`, each only when it has an entry. `--spec-only` checks the first
  two and prints the advice. A contract of 0.7 is judged as before.

### Changed

- **Breaking, for a contract of FLUID 0.8.0 only: `fluid plan`, `fluid apply` and
  `fluid generate iac` refuse a contract that is not consistent, and a field of
  `binding.location` that nothing reads for its platform and format**, such as `branch` or
  `workspace` on an AWS or BigQuery table. Such a field was accepted and ignored.
  `fluid validate` now reports it as an error too: remove the field.
