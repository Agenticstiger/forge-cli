### Added

- **A Snowflake binding's declared account is checked against the account the settings name.**
  `binding.location.account` (or `binding.properties.account`) was read by `fluid verify` only,
  so a contract that named one account could be applied to another. An account written as a
  locator (`xy12345`, `xy12345.eu-central-1`, `xy12345.us-east-2.aws`, or its host) is checked at
  the plan, together with its region and cloud when it names them; an account written as an
  `<organization>-<account>` name is compared with the name the provider is given, before
  `tofu init`, in `fluid plan --tofu`, `fluid apply`, its dry run, an apply of a saved plan and the
  apply after a build. A mismatch stops the run before anything is created, with a line that
  names the field and the settings and holds no account.
- When the provider is given no organization and account name that can be read (the settings hold
  a locator, or the profile it reads cannot be read safely), one plain line says which field was
  not checked and why, and the run goes on.
- `fluid validate` refuses an account written in a form Snowflake does not use, two different
  locators (or one locator in two regions) and two different organization-account names.

### Upgrade notes

- A contract whose `binding.location.account` names an account other than the one
  `SNOWFLAKE_ACCOUNT` (or `SNOWFLAKE_ORGANIZATION_NAME` and `SNOWFLAKE_ACCOUNT_NAME`, or the
  profile) names now stops at the plan. An `app-` prefix in `SNOWFLAKE_ACCOUNT` is read as part
  of the organization by the provider, so it is another account than the one the contract names
  without the prefix. `{{ env.SNOWFLAKE_ACCOUNT }}` is always the same account.
