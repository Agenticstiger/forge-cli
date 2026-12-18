### Changed

- **Snowflake grants give each permission what it needs, and no more.** `insert` grants `INSERT`
  only: Snowflake runs an insert without `SELECT`, so a role that only loads rows no longer reads
  the table. `update` and `delete` keep `SELECT`, without which Snowflake refuses them.
  `policy.authz.readers` and `writers` of a Snowflake expose are granted now, as on Databricks: a
  reader gets `SELECT`, a writer `INSERT`, `UPDATE`, `DELETE` and `SELECT` (on a view, `SELECT`),
  each principal mapped through `binding.principals` like an `accessPolicy` grant, and
  `fluid verify` checks them. Until now nothing granted them on Snowflake.
- `fluid policy compile` explains two Snowflake grants it compiles nothing for: an expose with no
  `location.database`, and a Snowflake-managed Iceberg table bound to another platform (no grant
  on its bucket either). `fluid diff --impact` shows `resources: []` as `[]`, and Lakekeeper keeps
  its empty-list wording for it alone; a resource written `"[]"` is reported as written.

### Upgrade notes

- **Snowflake: grants that would apply wider than written, or not at all, are refused.**
  `fluid validate`, `fluid plan`, `fluid generate iac` and `fluid apply` stop with the fix:
  - Permissions no Snowflake table privilege expresses: `admin`, `manage` and `create` (they
    compiled to `SELECT`), a word the schema does not know, and a grant that lists no permissions
    (policy compile read it as `read`; apply granted nothing). `fluid policy compile` exits 1 on
    these too. List the permissions the role needs, and grant ownership, schema privileges and
    administration in Snowflake itself.
  - `conditions` on a grant that covers a Snowflake expose: a Snowflake grant has none, so the
    grant was unconditional.
  - A grant scoped to an `exposeId` the contract does not have.
  - A principal of `policy.authz.readers` or `writers` that the binding does not map to a role
    (they are granted now): add it to `binding.principals`, or write it `role:<NAME>`.
  - `policy.authz.readers` or `writers` on an Iceberg expose in a Glue or REST catalog, as its
    `accessPolicy` grants already are: the module creates no table for it to grant on.
  - An `insert`-only grant on a Snowflake view or Iceberg table, which take `SELECT` only here:
    it would grant nothing. Scope it to the table exposes, or add `read`.
  - In `security.access_control.grants`, which only `fluid generate iac` reads (the schema has no
    `security` block, so validate, plan and apply refuse it): a grant that names an object type
    without the object, or the object without its type (it became a grant on the whole account;
    write `object_type: ACCOUNT` for an account privilege), and a privilege the contract's access
    declarations already grant the role on the same table, view, schema or database (two
    resources would hold it, and removing either would revoke it).
