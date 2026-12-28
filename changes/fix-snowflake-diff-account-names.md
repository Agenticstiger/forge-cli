### Fixed

- **`fluid diff` and `fluid verify --state-drift` compare the Snowflake account a contract names
  before they read the apply's state.** With another `<organization>-<account>` name in the
  Snowflake settings, the state pass could report the contract's objects as deleted or changed,
  although they were never looked for in their own account. It now says that the settings name
  another account and that the state was not compared, as `fluid plan --tofu` and `fluid apply`
  refuse such a run, and `fluid diff --exit-on-drift` then exits 2. A name that cannot be
  compared is noted, and the state is read. The refusals the plan makes itself (an account
  locator, a region, a column guard) say there too that the state was not compared. This covers
  the state pass only.
