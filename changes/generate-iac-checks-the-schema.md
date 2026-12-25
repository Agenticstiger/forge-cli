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
  2. The new module holds each grant at another address than the old one. Where it makes the same
     grant again, take the old address out of the state with `tofu state rm`, which changes nothing in
     Snowflake; `tofu state list` shows the addresses. That is each grant you declared again,
     `snowflake_grant_privileges_to_account_role.<id>_grant_<role>_<privilege>_<object>`, and also
     `USAGE` on the database and the schema, `<id>_grant_<role>_USAGE_<database>` and
     `<id>_grant_<role>_USAGE_<database>_<schema>`: the new module writes these two by itself for
     every role that it lets in, on a database and a schema that it creates. For one that it does not
     create it writes no `USAGE`: take that old address out of the state as well, and the grant stays
     in Snowflake. Without this step the apply can revoke the grant after it has made it, and still
     end without an error.
  3. Leave an old grant of more than you declare now, such as `ALL PRIVILEGES`, in the state:
     removed from it, nobody manages that grant any more. Its revoke can take the new, smaller grant
     with it: run `tofu apply` a second time, until `tofu plan` shows no change.
  4. Read `tofu plan` before you apply. It must destroy no grant that a role still needs, and it
     must take no `row_access_policy` off a `snowflake_table`. The second is a change in place, so
     the count of destroyed objects does not show it.
- The policies of that `security` block were created and put on nothing. Where somebody put one on
  by hand, look at it before you apply:
  - A row access policy on a table of the product: the table's own resource holds that setting, so
    `tofu apply` takes the filter off, perhaps without an error, and everybody who may read the
    table sees all its rows. Declare it in `policy.authz.rowFilters` first; the plan then shows the
    new policy in its place. If the drop of the old one fails because the table still uses it, run
    `tofu apply` again. (`fluid apply` stops before it takes a filter off, and says so.)
  - A masking policy on a column: Snowflake refuses to drop it, and the apply stops. To leave it as
    it is, take it out of the state with `tofu state rm`. To have `policy.authz.columnRestrictions`
    put its own mask there, take the old one off first. Until the apply has run, the column is
    readable without a mask, so stop its readers for that time.
- What has no place in the contract (views, streams, procedures, functions, grants on the account):
  to keep it, take it out of the state with `tofu state rm` and manage it outside forge.
- On AWS the refused keys are settings of a Redshift Serverless workgroup and its private endpoint.
  The next `tofu apply` deletes the endpoint; `tofu plan` shows what becomes of the settings.
