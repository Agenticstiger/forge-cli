### Changed

- **`fluid preview create` is faster.** Each read is one statement instead of two, and the grants
  of the database roles of Snowflake's own `SNOWFLAKE` database, many of which every role holds
  through PUBLIC, are no longer read: their privileges stay inside that database. A product bound
  to the `SNOWFLAKE` database is refused, and so is a session with no warehouse it may use, before
  anything is made.
