### Added

- **A Snowflake binding's declared account is checked against the account the settings name.**
  `binding.location.account` (or `binding.properties.account`) was not read by the module apply,
  while `fluid verify`, `fluid test` and an embedded SQL build signed in to it, so a contract
  that named one account could be applied to another. An account written as a locator
  (`xy12345`, `xy12345.eu-central-1`, `xy12345.us-east-2.aws`, or its host) is checked at the
  plan, together with its region and cloud when it names them; an account written as an
  `<organization>-<account>` name is compared with the name the provider is given, before
  `tofu init`, in `fluid plan --tofu`, `fluid apply`, its dry run, an apply of a saved plan and the
  apply after a build. A mismatch stops the run before anything is imported or created, with a
  line that names the field and the settings and holds no account.
- `tofu import` only warns when a check fails, so when existing objects would be taken over,
  `fluid apply`, its dry run and `fluid plan --tofu` first plan the data source that holds the
  account and region checks, and stop there. A region that does not match, like an account, is
  now refused before any refusal to take over an existing object.
- An apply of a saved plan plans these checks again before it applies anything.
- A plan that fails the account check reports only that, whatever else failed: `tofu`'s own
  output of the failure holds the account the session is in, so it is not shown, by `fluid apply`,
  `fluid plan --tofu` or the refresh plan of `fluid diff`.
- When the settings and the profile do not hold a readable organization and account name, one
  plain line says which field was not checked and why, and the run goes on.
- `fluid validate` refuses an account written in a form Snowflake does not use, two different
  locators (or one locator in two regions) and two different organization-account names.

### Upgrade notes

- A contract whose `binding.location.account` names an account other than the one
  `SNOWFLAKE_ACCOUNT` (or `SNOWFLAKE_ORGANIZATION_NAME` and `SNOWFLAKE_ACCOUNT_NAME`, or the
  profile) names now stops at the plan. An `app-` prefix in `SNOWFLAKE_ACCOUNT` is read as the
  organization name by the provider, so it is another account than the one the contract names
  without the prefix.
- `fluid validate` now stops on a `binding.location.account` that is no account identifier, and on
  Snowflake exposes that name different accounts or locators, also for a contract that passed
  before.
