### Fixed

- **An Airflow `aws.glue.ensure_table` task gives Glue the table the contract declares.** The
  generated DAG handed the task's params on as written, and its own helper read other names
  than `schema.columns`, `schema.partition_keys`, `s3_location` and `format`. A new table got
  no columns and no location, and a table that was there lost both on every run. Partition keys
  were lost however the task spelled them. The DAGs of `fluid generate schedule`,
  `fluid generate-airflow` and `fluid export --engine airflow` all did this. Iceberg tables
  were left alone.
- The task now changes only what it names on a table that is there: the owner, the retention,
  the parameters, the column comments and the SerDe settings stay. The columns it declares
  replace the table's list, so a column that only a crawler added goes from the definition.
  When nothing differs it updates nothing. A view or a resource link at that name fails the
  task, and so does a table that partitions by every column the task declares.
- `{{account_id}}` in the params of an AWS task is filled in with the account id when the DAG
  is generated. Airflow has no such variable, so the task failed when it ran, or used the name
  with the braces in it.

### Changed

- `fluid generate schedule`, `fluid generate-airflow` and `fluid export --engine airflow` refuse
  an `aws.glue.ensure_table` task, by its id, when it declares no columns, no location, a column
  or a partition key without a name and a type, a format other than `parquet`, `orc`, `json` or
  `csv`, or an Airflow template in the location. For an Iceberg table, remove the task: it never
  changed one. They refuse `{{account_id}}` when the account id is not known: set
  `AWS_ACCOUNT_ID`.

### Upgrade notes

- **Generate every Airflow DAG with an `aws.glue.ensure_table` task again, and deploy it.** A
  DAG file written by an earlier release carries the old helper and overwrites the table on
  its next run.
- To see whether a table was hit, run
  `aws glue get-table --database-name <database> --name <table>`. Any of these is a sign: no
  `Columns`, an empty `Location`, no `PartitionKeys` on a partitioned table, or the Parquet
  SerDe on files that are not Parquet. The old helper also dropped the owner, the retention, the
  description and the SerDe settings.
- The new task fills in what the contract declares. **If the files are not Parquet, name
  `format` in the task**, or the table keeps the Parquet SerDe. Take the rest from an older
  version of the table, if Glue still has one:
  `aws glue get-table-versions --database-name <database> --table-name <table>`.
