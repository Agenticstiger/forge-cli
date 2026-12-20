### Added

- **`fluid apply` warns when a build on Snowflake reads what the masks and row filters hide.**
  A column restriction or row filter covers only the roles it names, and a role that holds a
  covered role (directly, as a secondary role, or through the role hierarchy, as `SYSADMIN`
  holds the custom roles granted to it) is covered too. A build that runs as such a role reads
  the masked values and only the rows the filters let through, and writes them that way into
  what it builds. Before the build phase of `--mode amend-and-build` or `replace-and-build`,
  `--dry-run` included, the apply opens the session each selected build would run as and asks
  `IS_ROLE_IN_SESSION` for each covered role: inline SQL on Snowflake with the settings it runs
  with, and a dbt build on Snowflake with the profile forge generates (`resources.role`, else
  `SNOWFLAKE_ROLE`). It warns, naming `CURRENT_ROLE()`, the covered roles the session holds and
  each restriction, with the fix, and the apply goes on. A session that cannot be read, or
  needs a browser sign-in, is reported as not checked. A script, an acquisition, a job or a
  dbt project's own `profiles.yml` signs in on its own and is not checked. `fluid plan` notes
  the check when a restricted Snowflake expose and such a build meet.
