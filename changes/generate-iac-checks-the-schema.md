### Fixed

- **`fluid generate iac` checks the contract against the schema first,** as `fluid plan` and
  `fluid apply` do. A misspelled field (`polcy` for `policy`) was left out of the module without a
  word. The command now ends with exit 1, names the field and writes nothing.
- The error of `fluid plan`, `fluid apply` and `fluid generate iac` on such a contract starts with
  the errors, so the field is at the top.

### Upgrade notes

- A contract that `fluid validate` refuses because of the schema, or one written for a version
  before 0.7, gets no module from `fluid generate iac` any more. The error is
  `generate_iac_contract_invalid`, or `contract_version_unsupported` for the old version.
- One exception, for Google Cloud: a contract with `execution` at its top level, which no version
  of the schema knows, still gets its Cloud Run service and Cloud Scheduler job when nothing else is
  wrong with it. A warning says that a later version may stop reading it.
- `fluid generate iac` also refuses what `fluid plan` refuses beside the schema: an alert route that
  cannot work, and a change-data-capture sink without a usable `sink.changes`.
