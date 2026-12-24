### Fixed

- **The Snowflake starter reads its account from `SNOWFLAKE_ACCOUNT`.** The placeholder that
  `fluid init --quickstart --provider snowflake` wrote, `your_account`, is refused by
  `fluid validate`.
