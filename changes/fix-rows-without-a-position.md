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

- **Builds that fill one output lose no row any more.** A DuckDB build took the greatest value in the
  whole file or partitioned table for its next position. That could be the value of another build, and
  then its own later rows with lower values never came, with success, in every version. Now the
  position comes from the rows that the run itself has landed, and the run records say whose rows are
  in the place.
  - The first load of a build into a place that others fill brings all of its rows, also when an
    earlier run of it found no row.
  - Where rows can be its own and no position is kept, the run stops from FLUID 0.8 on and names the
    way out. Before 0.8 a warning names it.
  - After a full refresh of another build, whose file replaces the rows of every build, a build of a
    contract of FLUID 0.8 brings its rows back. Before 0.8 a warning says that they are gone.

- **A late row comes once.** With a late-arrival split, a run without a new row set the position back
  behind a late row with a greater value, and the next run added that row again.

- **Partitions go into the folder that the contract names, also when the name ends in a letter such
  as `ü`.** DuckDB before 2.0 takes that letter off and wrote the partitions of `orders ü` into
  `orders `, while the run ended with success. In a bucket such a build is refused there before it
  writes: install DuckDB 2.0 or later, or end the path with one of the letters a to z or a digit.

- **A damaged position file stops a Meltano build instead of loading everything again.** It counted as
  one that was taken away, and the target got the whole source a second time. From FLUID 0.8 on the
  run stops before it loads and names the file; before 0.8 a warning names it. A DuckDB build goes on
  after the greatest value in the place, as it does without a position. In a contract before 0.8 a
  file that is JSON and holds no position stops the run, as ever, now with its name and the way out
  in place of a `KeyError`.

### Upgrade notes

- Rows that were left out because two builds fill one output do not come by themselves, and a position
  that 0.59.0 or earlier kept can be the one of the other build. The next run says so: it warns before
  FLUID 0.8 and stops from 0.8 on. To have each row once, empty the output, delete the folders of these
  builds below `.fluid/runs/`, and run each of them again.
- After a run of this version, a run of 0.59.0 or earlier in the same folder knows only one position
  for a build. It can load rows a second time in a contract of the FLUID 0.8.0 preview with more than
  one place, and with Meltano in each. The next run of this version goes on after the rows that are
  there.
- In a contract of the FLUID 0.8.0 preview, several rows can share the greatest value, and some of
  them can be missing in the place. Which ones, the run cannot tell: it loads none of them, and a
  warning says how many the source and the place have.
- For a BigQuery table the run asks for the greatest value with a query, and BigQuery charges the
  reading of that column. Keep the folder `.fluid`, and no run has to ask.
