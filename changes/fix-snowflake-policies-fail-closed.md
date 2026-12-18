### Upgrade notes

- **Snowflake: more declarations that nothing applies are refused.** `fluid validate`,
  `fluid plan`, `fluid generate iac` and `fluid apply` stop with the fix:
  - `policy.privacy.rowLevelPolicy` on a Snowflake expose: declare the filter as
    `policy.authz.rowFilters`, which becomes a Snowflake row access policy.
  - `binding.governance` on a Snowflake binding: its keys (Lake Formation and the like) are
    another platform's.
  - A grant, a reader or a writer that covers a Snowflake view with no body, such as the views
    `fluid import` writes for dbt models. `fluid apply` does not create such a view (the build
    that materialises it does), and the grant used to be skipped with a log line while
    `fluid verify` expected it. Scope the grant with `resources` to the exposes `fluid apply`
    creates, and grant on the view where it is made (for a dbt model, its `grants` config).
- A Snowflake expose with no `location.database` is reported once, by the binding check, not a
  second time for the table it leaves unprovisioned.
