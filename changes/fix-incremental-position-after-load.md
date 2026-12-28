### Fixed

- **An `incremental_append` build into BigQuery no longer leaves out the rows of a failed load.** The
  position of the build moved when the rows were in the local file, before the load. After a load that
  failed or was stopped, the next run read only newer rows and ended with success, and the table never
  got the others. The position now moves after the load, so the next run reads them again. With
  `allowedLateness`, it judges them by the newest row it reads, as it does all rows: those that are
  too old by then go to the late rows.
- **An `incremental_append` build no longer replaces an object in a bucket with its newest rows.** A
  store replaces an object whole, so with the same `location.path` in each run, every run left only its
  own new rows there. A run that would replace the object of an earlier one now stops before it reads
  anything. A path that is another one in each run works as before, and so do files on this machine and
  tables with `partitionBy`.

### Upgrade notes

- If a load of an `incremental_append` build into BigQuery failed or was stopped before this release,
  its rows are missing in the table, also when later runs ended with success. To bring them back while
  the source still has all rows: empty the table, move the folder `.fluid/runs/<product>/<build>/`
  beside the contract away, and run the build. It starts anew and loads everything. If the build
  declares `allowedLateness`, take that out for this one run, or older rows go to the late rows. One run
  with `full_refresh` is not enough: it does not move the position, so the next `incremental_append` run
  loads the newest rows a second time.
- When BigQuery finishes a load but its answer does not reach forge, the run fails and the next one
  loads the same rows again. Look for double rows after such an error.
- With `allowedLateness`, a load into BigQuery that failed can leave late rows twice in their file,
  `.fluid/staging/<build>/<table>__late_events.<ext>`: they are written there before the load, and the
  next run reads them again. The table in BigQuery is right. Look for double rows in that file after a
  failed load.
- When the new refusal stops a build, the object holds only the rows of its last run. With
  `mode: full_refresh` each run writes all rows. For a Glue table in Parquet or CSV you can also set
  `binding.location.partitionBy`, so that each run adds files. Without a Glue table you can give each run
  a path of its own, such as `events/{{ env.RUN_DATE }}/`. For the last two, first move
  `.fluid/runs/<product>/<build>/` away, so that the build writes all rows once more, and delete the old
  object when you have checked the new ones.
- forge knows the objects of a build from its run records. If the position is there and the record is
  not, because it was deleted or the run was stopped before it wrote one, forge cannot tell, and the run
  goes on. `fluid retention sweep` deletes run records too, those older than 30 days unless the
  `retention` of the product says otherwise, and it keeps the position. Nor can forge tell for a stream
  whose name contains a word such as `auth`, `token` or `secret` (`authors`, for example): up to 0.55.0
  the record masked its object. Copy that object away before the first run with this release, which may
  replace it. Every later run is refused like the others.
