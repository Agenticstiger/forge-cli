### Fixed

- **A Snowflake task from `orchestration.tasks` is created as the entry declares it, or refused.**
  A Snowflake product's planner makes a Snowflake task of each entry with a `name` and `sql`, in
  the database and schema of the run's Snowflake settings. Four entries passed `fluid validate`
  and then did something else:
  - a schedule of `<n> HOUR[S]` was written as a cron expression, which Snowflake refuses at
    apply. It is now that many minutes (`3 HOURS` is 180 minutes);
  - a schedule in no form Snowflake reads reached Snowflake. `fluid validate` and the emitter now
    accept `<n> MINUTE[S]` and `<n> HOUR[S]` (1 to 11520 minutes) and a cron expression of five
    fields and a time zone (`0 9 * * MON-FRI Europe/Zurich`, with or without `USING CRON`), and
    refuse anything else, naming the forms. `<n> SECONDS`, which Snowflake reads, is refused too:
    the task schedule forge writes holds minutes or a cron expression;
  - an entry with `sql` and an Airflow `operator` or `type` was both a Snowflake task and an
    Airflow task. It is refused; keep one of the two, or split the entry;
  - an entry with `sql` and no `name` made no task. It is refused.
- **A Snowflake task with no database or schema to be created in is refused, not left out.**
  When the run's Snowflake settings named no database or schema, the module left the task out
  without a word. `fluid apply` and `fluid generate iac` now stop and name the settings to set
  (`SNOWFLAKE_DATABASE` and `SNOWFLAKE_SCHEMA`, or the connection profile).
- **An `orchestration` or `orchestration.tasks` the Snowflake planner cannot read is refused.**
  An `orchestration` that is not a mapping, `tasks` that is not a list, or an entry that is not a
  mapping stopped the planner, and the run then planned none of the product's tasks, views and
  streams, with no message. `fluid validate` and the emitter now refuse it.
- **A warehouse the module creates is written as a STANDARD warehouse.** A warehouse created with
  no type takes the account's default type, which can be adaptive, and an adaptive warehouse
  ignores its size and its auto-suspend; the provider already creates a standard one, and the
  module now says so itself. A warehouse forge created before plans no change.

### Upgrade notes

- `fluid validate` refuses, for a Snowflake product, an `orchestration.tasks` entry with `sql` and
  an Airflow `operator` or `type`, one with `sql` and no `name`, an `orchestration` or `tasks` of
  the wrong shape, and a schedule forge cannot write as Snowflake reads it (a cron expression
  without a time zone, `?`, `#` or `W` in a cron field, a weekday of 7, a range that runs
  backwards, a day no listed month has, a value out of its field's range, a time zone not spelled
  as IANA spells it, more than 11520 minutes, a schedule in seconds). Write the schedule in a
  form the message names. `fluid validate` reads the contract as written, so it leaves a schedule
  that holds a `{{ env.NAME }}` placeholder to `fluid apply`, which reads it filled in and
  refuses the same schedules.
- `fluid apply` and `fluid generate iac` stop on a Snowflake product with tasks when the run's
  Snowflake settings name no database or schema, where the tasks were left out before. Set
  `SNOWFLAKE_DATABASE` and `SNOWFLAKE_SCHEMA`, or remove the entries.
