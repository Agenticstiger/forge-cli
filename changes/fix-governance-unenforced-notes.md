### Fixed

- **A contract that declares `policy.privacy.rowLevelPolicy` on an AWS or GCP expose is refused.**
  No AWS or GCP emitter reads the field, so the module was applied with exit 0 and the table was
  readable without the row-level restriction the contract promised. `fluid validate`,
  `fluid plan`, `fluid generate iac` and `fluid apply` now refuse it, as they already do on
  Databricks, and the message names `policy.authz.rowFilters`, which BigQuery (row access
  policies) and AWS Glue tables (Lake Formation data cells filters) enforce. On a local file the
  field gets a note instead.
- **Governance a target does not apply is now said, not skipped.** `fluid validate` adds a note
  (never a warning, so `fluid validate --strict` and `fluid ship` pass as before), and
  `fluid plan` and `fluid apply` print it, when a local expose declares `accessPolicy`,
  `policy.authz` or `lifecycle.expire` (a local file has no principals and nothing deletes it),
  or when an AWS or GCP expose declares `policy.authz.readers` or `writers` that no grant is
  written from. `fluid plan` and `fluid apply` also print, as a warning, the existing
  `accessPolicy.grants` finding for an AWS binding with no Lake Formation grants. Nothing is
  written to `plan.json`, so no plan digest moves.
- **`fluid policy-apply` says what it did not apply.** On GCP it prints that IAM is provisioned
  by `fluid apply`, and on AWS it says access is written only as the binding's
  `governance.lakeFormation` grants. The exit code is unchanged.

### Upgrade notes

- A contract that validates today is refused when an AWS or GCP expose declares
  `policy.privacy.rowLevelPolicy`. Remove it and write the rule as `policy.authz.rowFilters`
  (BigQuery tables, and AWS Glue tables with `governance.lakeFormation` grants).
