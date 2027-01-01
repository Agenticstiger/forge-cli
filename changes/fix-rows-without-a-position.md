### Fixed

- **An incremental load no longer adds every row a second time without a word.** That happened when
  no position was kept and the place held rows already: after a full refresh, and where the folder
  `.fluid` is not kept from one run to the next, as on a fresh runner of a pipeline. A DuckDB build
  then read the whole source and added it to the file, the partitions or the BigQuery table, and the
  run ended with success.
  - **From FLUID 0.8 on** the run goes on after the greatest value of the `cursor_field` in the place,
    as dbt does. Where that value says nothing, the run stops before it writes and names the ways
    out: the output does not have the column, has it in another type, or holds numbers as text.
  - **Before 0.8** the run loads what it did before, and a warning says it first. A warning also comes
    when a full refresh has written the place after the position was reached.

- **A damaged position file stops a Meltano build instead of loading everything again.** It counted as
  one that was taken away, and the target got the whole source a second time. From FLUID 0.8 on the
  run stops before it loads and names the file; before 0.8 a warning names it. A DuckDB build goes on
  after the greatest value in the place, as it does without a position. In a contract before 0.8 a
  file that is JSON and holds no position stops the run, as ever, now with its name and the way out
  in place of a `KeyError`.

### Upgrade notes

- In a contract of the FLUID 0.8.0 preview, several rows can share the greatest value, and some of
  them can be missing in the place. Which ones, the run cannot tell: it loads none of them, and a
  warning says how many the source and the place have.
- For a BigQuery table the run asks for the greatest value with a query, and BigQuery charges the
  reading of that column. Keep the folder `.fluid`, and no run has to ask.
