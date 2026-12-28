### Fixed

- **A dlt, Meltano or Airbyte build no longer reports success when its rows went to a local store
  instead of where its expose is bound.** Each of these engines has one that it writes when nothing
  else is chosen, a DuckDB file in most cases. For an expose on a warehouse, a bucket or a broker the
  build filled that store and ended with success. It now fails before it reads a row, names the
  binding and says what to set.
- Each dlt build of a contract has a working folder of its own. They shared the first one's, and dlt
  loads what a failed run left there into the destination of the run after it.

### Upgrade notes

- An expose is on this machine when its platform is `local` or `duckdb`, or it has none, and its path
  is no address such as `s3://` (`file://` names a file on this machine). For any other expose, also
  `kubernetes` and `other`, these builds ended with success and now fail:
  - `engine: dlt` without `properties.dlt.destination`. Set the destination. `duckdb` still writes a
    local file, and a warning says that the bound table is not filled. For a path such as
    `s3://`, that file is now `.fluid/dlt/<product>/<build>/pipeline.duckdb`; it was in a folder
    named `s3:`. If the build loads incrementally and now gets another destination, set a new
    `properties.dlt.pipeline_name` too. dlt can go on from the rows it loaded into the local
    file, and then only newer ones arrive.
  - `engine: dlt` with `destination: filesystem`, which writes a local folder.
  - `engine: meltano`, unless the platform is `snowflake`, `bigquery`, `redshift` or `postgres`, or
    the format starts with one of these names. If the build loads incrementally and now gets another
    dataset or place, first remove `.fluid/runs/<product>/<build>/cursors/`, or only newer rows arrive
    there. Check them before you delete the old ones.
  - `engine: airbyte` with `deployment.mode: embedded`, when forge finds no PyAirbyte cache for the
    platform. BigQuery is such a case for now, as `gcp` and as `bigquery`.
  - `engine: airbyte` on a server, when forge would ask it for a JSON file. That is so without
    `properties.airbyte.destination_definition_id`, unless the platform is `snowflake` or `gcp`, or
    the format names Snowflake, BigQuery or Postgres.
- One build of these engines writes all its rows to one place. When its outputs are bound to
  different platforms, it fails now; the rows went where the first one is bound, and the others
  stayed empty. A dlt build with a destination and an Airbyte build with a
  `destination_definition_id` are not checked.
- `fluid validate`, `fluid plan` and `fluid apply --dry-run` do not report these builds yet.
- With dlt's `restore_from_destination` switched off, the position of a dlt build is only in its
  working folder. The second dlt build of one `fluid apply`, and each one after it, kept its position in
  the folder of the first. Into any destination but BigQuery, such a build now starts in an empty folder
  and loads all rows again; with `incremental_append` they are then in the table twice. Before its first run, copy
  `.fluid/dlt/<product>/<first build>/pipelines/<pipeline name>` to the same place below its own
  `.fluid/dlt/<product>/<build>/`. For BigQuery the build stops and says so.
- If you set `DLT_DATA_DIR` yourself, all dlt builds share that folder. Give each a
  `properties.dlt.pipeline_name` of its own when they write to different destinations.
