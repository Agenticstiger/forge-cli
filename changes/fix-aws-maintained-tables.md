### Fixed

- **forge no longer manages a table it only maintains:** one whose expose names a `runtime`
  other than `local` in `iceberg.maintenance`, and that no build of the contract writes. A build
  that lists the expose in `outputs` keeps it managed, and so does a build whose `outputs` name no
  expose of the contract (none at all, or a dbt model), since it may write the table (a note says
  so). The table's S3 bucket (with
  `force_destroy`), Glue database and Glue table are now looked up, not declared, and forge
  writes no lifecycle rule, default encryption or KMS key for that bucket. The Lake Formation
  grants, tags and filters of the contract are still written. A bucket or database that another
  expose uses stays managed. A table or bucket that does not exist stops `fluid apply`, its dry
  run and `fluid plan --tofu` with a message that names it (`maintained-table-missing`).
- **A dropped `partitionBy` takes its partition projection with it.** The `projection.*`
  parameters forge wrote are removed from the Glue table when the contract drops the partition
  keys, which still needs `--allow-data-loss`. Where the OpenTofu state does not show that forge
  wrote them, they are kept and named, and you delete them by hand. One set by hand in a form
  forge writes itself, on the same keys, cannot be told from forge's while the state records a
  projection, and is removed too. A plan that would remove anything else is refused
  (`table_projection_not_removed`).
- **Governing a table of another owner is asked for.** Where a plan would write Lake Formation
  settings or a bucket policy for a maintained table that does not carry this product's marker,
  it stops unless given `--adopt-tables` (`maintained_table_not_owned`). If the plan does not show
  whose the table is, it stops too (`maintained-table-owner-unread`): run the command again. A table
  that reads another location than the contract names, or that names none, stops the plan
  (`maintained-table-location`), and two
  exposes that name one such table at two locations are refused (`maintained-table-twice`).

### Upgrade notes

- **An existing table forge only maintains is forgotten, not destroyed.** The first apply takes
  its bucket, database, table, partition trigger, lifecycle rules, default encryption and KMS key
  out of the OpenTofu state (`removed` blocks with `destroy = false`). The live objects and their
  settings stay as they are, and forgetting needs no flag. From then on forge does not change
  them: a new `retention` or `encryption` for that bucket is its team's to apply.
- **Apply once with the contract unchanged** before you remove, rename or move such an expose,
  or run `tofu destroy` yourself. Adding `binding.location.region`, where the sovereignty policy
  asks for it, does not count as a change. If that apply says that the table reads another
  location, correct `location.path` first. A corrected `bucket` has other addresses: before you
  apply, take each one of the old bucket out of the state with `tofu state rm` (`aws_s3_bucket`,
  `aws_s3_bucket_lifecycle_configuration`, `aws_s3_bucket_server_side_encryption_configuration`,
  `aws_kms_key` and `aws_kms_alias`), and do not pass `--allow-data-loss` for them: it would
  delete the key that the table's files are encrypted with. Until that apply the state still holds
  the bucket, database and table. A plan without the expose then destroys them, which `fluid
  apply` stops at the data-loss gate, and `tofu destroy` does not honour the `removed` blocks: it
  deletes them, the bucket with its objects.
- A KMS key forge made for such a bucket (`encryption.kms: product`) stays with its policy,
  which no longer follows the contract: a new grantee gets no decrypt and a removed one keeps
  it. Change the key's policy by hand.
- The table must exist before `fluid apply`: its own team creates it. The identity that applies
  needs `glue:GetTable` on it, `DESCRIBE` where Lake Formation governs it, and `s3:ListBucket`
  on its bucket.
- Where the contract grants the table to another account, the module still writes the bucket
  policy for it, as before, and that replaces the whole policy of the bucket. If the team has a
  policy of its own there, set `governance.lakeFormation.bucketPolicy: none` and add the statement
  to theirs.
- Do not go back to an earlier release on such a state. It takes the bucket and database as its
  own again, and the table too where it carries this product's marker (else it refuses without
  `--adopt-tables`), and its `force_destroy` bucket deletes its objects on a destroy.
- OpenTofu removes the table's layout trigger before it updates the table. If an apply that
  drops the partition keys fails between the two, the next run can no longer tell who wrote the
  projection: it keeps it and names it, for you to delete.
- A `projection.*` left on a table whose keys an earlier release already dropped is not removed.
  Set `projection.enabled` to `false` on the table.
