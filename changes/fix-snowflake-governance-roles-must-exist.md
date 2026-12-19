### Fixed

- **A Snowflake plan stops when a role the contract names does not exist.** Every role a
  grant, column restriction or row filter names is read with `SHOW ROLES` at plan time
  (`data.snowflake_account_roles`), and the plan fails, before any change, when no role has
  that exact name, with a message that names the role. A grant to a missing role used to fail
  half way through an apply, and a mask or row filter naming one covered nobody, which left
  the column or the rows readable. The comparison is exact: a role differs from one whose
  name differs only by case.

### Added

- `fluid verify` on Snowflake shows whether the identity running it holds a role that a
  column restriction or row filter covers (`covered_roles`). Such an identity reads masked
  values and filtered rows, and a build or table owner running as it writes them downstream
  that way. The row warns and never fails the run.

### Upgrade notes

- A Snowflake plan now needs each role the contract grants to, masks for or filters rows for
  to exist before `fluid apply`. Create the role first, or correct its name in the contract
  (an unquoted name is stored upper case; a quoted one keeps its case).
