### Fixed

- **`fluid generate iac` checks the contract against the schema first,** as `fluid plan` and
  `fluid apply` do. A misspelled field (`polcy` for `policy`) was left out of the module without a
  word. The command now ends with exit 1, names the field and writes nothing.

### Upgrade notes

- A contract that `fluid validate` refuses because of the schema, or one written for a version
  before 0.7, gets no module from `fluid generate iac` any more. The error is
  `generate_iac_contract_invalid`, or `contract_version_unsupported` for the old version.
- One exception, for Google Cloud: a contract with `execution` at its top level, which no version
  of the schema knows, still gets its Cloud Run service and Cloud Scheduler job when nothing else is
  wrong with it. A warning says that a later version may stop reading it.
- `fluid generate iac` also refuses what `fluid plan` refuses beside the schema: an alert route that
  cannot work, and a change-data-capture sink without a usable `sink.changes`.
- If you applied a module that an earlier version wrote for such a contract, its state holds what
  came from the refused keys. On Snowflake these are the grants, masking policies and row access
  policies of a top-level `security` block, and views, streams, procedures and functions. Once the
  keys are gone from the contract, the next `tofu apply` revokes these grants and drops the rest. To
  keep access that people need, go in this order:
  1. Declare it in the contract: grants in `accessPolicy`, readers, masks and row filters in
     `policy.authz`. Generate the module again.
  2. The new module holds a grant at another address than the old one. For each grant that you
     declared again, take the old address out of the state: `tofu state list` shows it as
     `snowflake_grant_privileges_to_account_role.<id>_grant_<role>_<privilege>_<object>`, and
     `tofu state rm` removes it there without a change in Snowflake. Without this step the apply can
     revoke the grant after it has made it, and still end without an error.
  3. Read `tofu plan`. It must destroy nothing that the contract still declares.
- The policies of that `security` block were created and put on no table. Where somebody put one on
  a table or a column by hand, Snowflake refuses to drop it and the apply stops. Take it off first,
  also where `policy.authz` is to put a policy of its own there. Until the apply has run, that table
  or column is readable without it, so stop its readers for that time.
- What has no place in the contract (views, streams, procedures, functions, grants on the account):
  to keep it, take it out of the state with `tofu state rm` and manage it outside forge.
- On AWS the refused keys are settings of a Redshift Serverless workgroup and its private endpoint.
  The next `tofu apply` deletes the endpoint; `tofu plan` shows what becomes of the settings.
