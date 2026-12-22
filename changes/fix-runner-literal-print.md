### Fixed

- **A build's banner and messages print contract text as written.** `fluid apply` prints a line
  for each build it runs: its id, trigger type, script or dbt project path, dbt command, the SQL
  of a dry run, the platform, a cron string, a landing or table name, and the text of an error or
  a warning. Those lines now show the text as it is in the contract. Bracketed words such as
  `[bold]x[/]` and a lone `[/]` print as they are (a lone `[/]` no longer ends the run with an
  error), `a[1]` in a SQL preview keeps its index, and a control character prints spelled out
  (`\x1b`). A line break inside a one-line field such as an id, a trigger type, a path or a
  platform name prints as `\n`, so it cannot start a line of its own. Secrets in these lines are
  masked as `***REDACTED***`. The output of a failed dbt or python child process prints as
  written, so a bracketed word in it does not end the build.

### Upgrade notes

- A line of build output that held bracketed text now shows the brackets and what is inside them.
  Plain text prints as before.
