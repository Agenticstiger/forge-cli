### Fixed

- **Two tables of one name in two Glue databases keep the Lake Formation governance of both.**
  The addresses of grants, LF-tag associations, data cells filters and view grants named the
  table and not its database, so `east.orders` and `west.orders` shared one address, and the
  module kept only the last one's resources, with no error. Each address now names both.
- **A changed list of grants touches only the principals that changed.** A grant's address went
  by its place in `governance.lakeFormation.grants`, so dropping, inserting or swapping an entry
  moved the later ones to other addresses, and OpenTofu could revoke a grant after making it.
  Each principal now has one resource on a table, with the permissions of all its entries and
  what a Spark job or a masked view's definer needs there. A grant through a row filter has its
  own, and so has the whole-table grant of a job or definer whose entry limits the columns. A
  role that forge makes for a Spark job, and that `grants` also names by its ARN, still has two:
  give such a role no grant option.
- **No plan revokes a live grant that another address declares.** `fluid apply`, `fluid plan
  --tofu`, `fluid diff` and `fluid verify --state-drift` compare what the state holds with what
  the contract declares, move or forget the old address, and plan again. Where the plan does
  not settle it, the run stops and names both addresses (`same_object_destroyed`).
- **A grant option follows the contract:** one that the contract no longer names is revoked at the
  next apply, except on a grant limited to some columns whose principal also has a grant on the
  whole table with an option.

### Upgrade notes

- For a module from `fluid generate iac` that you apply with `tofu` yourself, do the upgrade and a
  change of `grants` in two steps: apply the unchanged contract first. The module's `moved` blocks
  go by the place in the list, and only `fluid apply` checks them against the state. In one step a
  grant that both lists hold can end up revoked; no principal gets more than the contract says.
  Where a block cannot do it, the command prints the `tofu state` lines to run before the first
  plan.
- The first `fluid apply` of a contract with Lake Formation governance, or with a Spark build on
  a Glue table where Lake Formation governs new tables, lists moves: `moved: 3 resource(s) have a
  new address in the state`, then each old and new address. An unchanged contract plans no grant to
  destroy, except for a grant option it does not name (see below). If two tables shared an address,
  the apply also creates the resources that were missing. Look at it first with `--dry-run`, and
  stop if the plan destroys anything else that you did not remove from the contract.
- These contracts are refused now, by `fluid validate` too, when Lake Formation governance is on
  one of the two exposes or both: two exposes on the same Glue database and table, and two names
  that fold to one key, such as the databases `sales-eu` and `sales_eu`. The module held only one
  of the two. Declare the table in one expose, or rename one of them. A masked view counts as a
  table: with a mask on `orders`, no other expose can be on `orders_masked` in that database.
- If the state is still at the location that contracts without a packaging block shared, run one
  `fluid apply` with 0.53.0 or 0.54.0 first, which copies it. The first apply of this release can
  refuse the copy with `state_env_shared_undeclared`, where a grant's address changes and has no
  `moved` block or the grants of one principal are joined.
- The first apply after the upgrade can revoke grant options that the contract does not name, also
  one that was added by hand. It replaces the principal's grant for that. `fluid plan --tofu` and
  `fluid apply --dry-run` list the grants they replace, by address, under `access grant(s)`. To keep
  an option, name it in `permissionsWithGrantOption` first.
- When a masked view's definer is no longer the definer, and an entry of `grants` still limits its
  columns, the run stops with `same_object_destroyed`. Revoke the definer's grant on the whole
  table in Lake Formation, take its address out of the state as the message says, and run again.
- A changed permission replaces the principal's grant, as before: the provider revokes the old one
  and then makes the new one, so for that moment the principal has none.
- Do not go back to an earlier release after that apply. It does not know the new addresses, so
  its plan destroys each grant and creates it again, in no set order, and a grant can end up
  revoked. If you must, run `fluid apply` once more with it afterwards and check the grants.
- Make a saved plan again after the upgrade: one from an earlier release still has the old
  addresses.
