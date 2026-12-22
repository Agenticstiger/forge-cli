### Changed

- **`fluid apply` stops before it takes a row access or masking policy off a Snowflake
  table.** The plan review stops a plan that unsets a table's row access policy which the
  contract does not declare (one set outside forge, or one the contract no longer declares),
  that replaces such a policy with the one the contract declares, or that leaves a column
  without the masking policy it holds on a table that stays. The stop is
  `opentofu_policy_removal_gate`, and each line names the table, the column and the policy,
  with its fix: declare the rule in the contract (`policy.authz.rowFilters`,
  `policy.authz.columnRestrictions`) to keep the policy, or pass `--allow-policy-removal`
  (also on `fluid ship`) to take it off, which the apply logs at WARNING. A row access policy
  of the contract's own that the plan replaces with its own new one (a changed filter) does
  not stop. `--allow-data-loss` does not cover the stop. `fluid plan --tofu` says ahead when
  the apply will stop. The check runs for every apply of a saved plan, and the apply after a
  build says that the build ran when it stops.

### Upgrade notes

- Removing a row filter or a column restriction from a Snowflake contract needs
  `--allow-policy-removal` on the apply that takes its policy off the table.
- A Snowflake table that holds a row access policy set outside forge, in a contract that
  declares no row filter for it, stops the apply: declare the filter in the contract, or pass
  `--allow-policy-removal` once to take the policy off.

### Known issues

- A masking policy or a tag set on a forge table, or on one of its columns, outside the
  contract is left as it is by an apply. A plan that replaces the table (which needs
  `--allow-data-loss`) loses tags set outside the contract with the old table, and the stop
  names only the masking policies.
