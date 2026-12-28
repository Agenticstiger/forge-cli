# `fluid verify` on an AWS S3 + Glue binding

An expose bound like this is provisioned by `fluid apply` as an S3 prefix plus a
Glue catalog table that points at it, and the build writes its rows into the
prefix:

```yaml
binding:
  platform: aws
  format: parquet
  location:
    database: demo_bronze
    table: customer_subscriptions
    bucket: northwind-demo-lake
    path: bronze/customer_subscriptions/
    region: eu-north-1
```

`fluid verify` (stage 9) checks it against the live account, in the binding's
region:

| Check | How | Result when it fails |
|---|---|---|
| The table exists | `glue:GetTable` | error (always exit 1); for a reference-only expose, INFO and not counted (see below) |
| Columns match the contract | Glue columns + partition keys against `contract.schema`, types folded through the same Hive type map `fluid apply` declares them with | missing column / changed type: CRITICAL; extra column: INFO |
| The table reads the binding's prefix | Glue `StorageDescriptor.Location` against `s3://<bucket>/<path>` | CRITICAL |
| Athena can read it | `SELECT COUNT(*)` through Athena, polled until it finishes or the timeout passes | query FAILED, CANCELLED or timed out: error (always exit 1); a timed-out query is stopped, and the error says so only when the stop succeeded |
| It serves what the build landed | the count against the run records of the acquisition build that writes the expose (see below) | CRITICAL |
| It is not empty | a count of 0, with or without a run record | CRITICAL; for a reference-only expose with no run of its own to compare with, INFO (see below) |
| Masked columns landed treated | for an expose with `policy.privacy.masking`, the same query counts each masked column's non-null values that lack their strategy's shape (`count_if(... NOT regexp_like(..., '\A(?:<shape>)\z'))`): 64 lowercase hex for `hash`, 32 for `tokenize`, `aesgcm:v1:` and base64url for `encrypt`, the kept characters around `*` for `mask` | one such value: CRITICAL. Only counts leave the query, never a value. A masked column the Glue table lacks, and `k_anonymity` (refused at landing, no per-value shape), fail too |
| The bucket expires the data on the contract's schedule (only with `exposes[].lifecycle {retention, expire: true}`) | `s3:GetLifecycleConfiguration`: the enabled rules whose filter is a plain prefix covering the binding's prefix; the earliest `Expiration.Days` among them, which is what S3 applies, against `retention` in days. Also every enabled rule that reaches only some of those objects (a `Tag`, `ObjectSizeGreaterThan` or `ObjectSizeLessThan` filter, alone or in `And`, or a narrower prefix inside the binding's) and expires them in fewer days | no such rule, or another number of days: CRITICAL; a rule that expires some objects sooner: CRITICAL, naming the rule, with its own remedy (remove or narrow it), and when the retention is not applied either, one remedy for both (re-apply, which replaces the sooner rule on a bucket the product owns); the configuration cannot be read: error |
| The objects are encrypted with the declared key (only with `binding.encryption`, `kms` other than `none`) | the key resolved with `kms:DescribeKey` (the product key by its alias `alias/fluid/<contract id>/<bucket>`, an alias or ARN as written), which must answer `KeyState: Enabled`, then `s3:HeadObject` on every object under the prefix, up to 1000 | a key that is disabled, pending deletion or in any other state: CRITICAL, with the remedy for that state (for `PendingDeletion`, `kms:CancelKeyDeletion` then `kms:EnableKey`: a re-apply would create a new key and strand the objects under this one); an object that is not `aws:kms` with that key, or a key that does not exist: CRITICAL, naming the objects; no object yet: INFO; a call that fails: error |

CRITICAL fails `fluid verify --strict`; INFO fails only with `--fail-on-warning`.
An error fails `fluid verify` with or without `--strict`. When the count query
fails, or a storage check could not run, the error also names each storage
check that failed and its remedy: a bucket whose default key is disabled or
pending deletion refuses the result Athena writes under it, so the key's state
is usually why.

Glue columns declare no nullability, so the constraints dimension has nothing
to compare and says so in the JSON report.

A reference-only expose is one that no build of the contract writes, or that
only builds with a `pattern` of `reference`, `hybrid-reference` or
`external-reference` write (`builds[].outputs` says which build writes what).
It leaves the rows to a pipeline outside forge, which on the first run has not
written yet. `fluid apply` still
creates the Glue table, so the table exists and is empty. That is reported
with `dimensions.row_count.status: info` and severity INFO, and it does not
fail the run under `--strict` or `--fail-on-warning`, the same as a missing
table of such an expose. The schema and location are still checked. When a
run of the contract's own acquisition build says it landed rows in the table,
an empty table fails as usual.
For a table that is not there yet, a build without a `pattern` counts as one
too, unless its engine is `sql`.

### Which run the table is held to

The build writes a run record into the contract directory's
`.fluid/runs/<contract.id>/<build.id>/runs/<run id>.json`. A CI pipeline that
runs verify in a separate stage has to carry that directory over for the
comparison to happen. The duckdb runner records, in `facets.landed`, what the
comparison needs:

```json
"facets": {
  "landed": {
    "mode": "full_refresh",
    "rows_from": "write",
    "destinations": {"public.product_subscription": "s3://northwind-demo-lake/bronze/customer_subscriptions/customer_subscriptions.parquet"}
  }
}
```

`destinations` maps each stream to the URI it wrote (a local file is recorded
relative to the contract directory). `rows_from: write` says `records_total` is
the row count DuckDB's `COPY ... TO` returned for the write; `source_count` is
a second read of the source, and `write_before_late_arrival_split` is the write's
count before the late-arrival split moved rows out of the file. Neither of the
last two is a count of what the destination holds.

For a Glue table partitioned by `binding.location.partitionBy`, the record also
has `facets.partition_registration`, so a pipeline can act without reading a log:

```json
"partition_registration": {
  "status": "registered",
  "new": 2,
  "existing": 40,
  "ignored_folders": 0,
  "skipped_folders": 0,
  "error_code": null
}
```

After it writes, the build registers in Glue every `<key>=<value>/` folder under
the table's location that is not registered yet, those of earlier runs too, when
the contract declares no Athena partition projection. It never changes or
removes a partition.

| `status` | Meaning |
|---|---|
| `registered` | Every partition folder Athena can read is registered. `new` were added, `existing` were there |
| `not_needed` | The contract declares a projection, or the live table has one; or the build did not write to S3; or one of the store written and the Glue catalog is AWS's and the other is not, or a `connection.s3.endpoint` is not AWS's (`error_code` is then `NonAwsEndpoint`). No partition was registered |
| `refused` | AWS did not let the build do it, boto3 or credentials are missing, or the contract's `connection.s3` block has no key pair (`NoCredentialsInContract`) |
| `failed` | Another AWS error, more than 2,000 list calls needed (`TooManyFolders`), or the live table does not match the contract (`TableLocationMismatch`, `PartitionKeysMismatch`, `UnsupportedLayout`), or a partition is registered at another folder than the one of its value (`PartitionLocationMismatch`), which is left as it is |

`new` counts all that were registered, also after the first failure.
`ignored_folders` counts folders that are not `<key>=<value>/` for the key of
their level, and a second spelling of one value. `skipped_folders` counts folders
Athena cannot read, which are not registered: a value that does not fit the key's
type (a timestamp under a `date` key), an empty value, or the key's name in
another case. The build logs one warning for them.

`refused` and `failed` do not fail the build. It logs one warning with the AWS
error code and what to do, never AWS's message. The build needs `glue:GetTable`,
`glue:GetPartitions` and `glue:BatchCreatePartition` on the catalog, the database
and the table, and `s3:ListBucket` on the bucket. `MSCK REPAIR TABLE db.table`
registers them by hand. It signs as its write does, and asks in the binding's
region, else the one the write uses.

For a projected table, the build refuses, before it writes, rows whose key the
projection never reaches (a value outside an enum or integer range, a date before
1970-01-01). If the source changes between that check and the write, the stream
fails after it: remove that run's files before running again. Verify lists the
table's folders and reports those Athena does not read as
`dimensions.partition_folders.status: warn`, which never fails the run; it also
warns when the live table does not have the declared projection yet. It does not
list, and says `skip`, when the table reads another location than the binding,
when the allow list refuses it, or when the listing fails.

The contract directory serves every target an overlay selects, so its records
mix local and cloud runs of the same build. Verify walks them newest first,
passes over runs whose destinations all lie outside this table's
`s3://<bucket>/<path>`, and takes the newest one inside it. The count is then
held to it by the mode that run recorded:

| Recorded mode | Rule (`compared_with.rule`) |
|---|---|
| `full_refresh` | `equal`: the count equals that run's `records_total` |
| `incremental_append` | `at_least_cumulative`: the count is at least the sum of `records_total` over the runs back to and including the last `full_refresh` run (`compared_with.runs` lists them). The walk also stops at a run that failed, did not count at the write, recorded another mode or does not say where it landed; the sum is still a floor, because an append removes no row. `compared_with.reached_full_load` says whether the walk reached a `full_refresh` run; when it did not (a CI stage has only the records it carried over), the message says earlier runs may be missing from the floor |
| anything else | `reported`: a merge, dedup, CDC or streaming load can update or delete rows, so the count bounds nothing |

Reported with the reason and never gated: a build that is not
`pattern: acquisition` (the dbt runner's `records_total` counts dbt nodes, not
rows); no run record; no run that landed in this table; a newest candidate run
that does not record its destinations (a run from before they were recorded, or
another engine); a run that did not succeed; and a run that did not count at the
write. In each case only an empty table fails.

Only formats the Glue table is emitted with Hive storage classes for are checked
this way (today `parquet`, the format the builds write). Other formats keep the
"no verifier" answer: it is reported and does not fail the run on its own. A
`--strict` run in which every expose was skipped verified nothing and fails;
`--warn-only` accepts it.

## Options

| Flag | Env var | Default |
|---|---|---|
| `--athena-output-location S3_URI` | `FLUID_ATHENA_OUTPUT_LOCATION` | see below |
| `--athena-workgroup NAME` | `FLUID_ATHENA_WORKGROUP` | `primary` |
| `--athena-timeout SECONDS` | `FLUID_ATHENA_TIMEOUT_SECONDS` | `300` |

The flag wins over the env var. An invalid value is a verification error, not a
silent fallback, and so is each of these, found before any AWS call: no region;
a region that is not an AWS region name; a database, table or bucket that is
still a `{{ env.* }}` template after resolution (the error names the variable);
a database or table name with anything but letters, digits and underscores (a
name may start with a digit: the query double-quotes both).

`{{ env.* }}` templates in the binding are resolved the way `fluid apply`
resolves them before it creates the table (`resolve_env_templates_in_contract`),
so verify looks for the table apply created. That resolver leaves a
placeholder whose name looks like a credential (`{{ env.X_PASSWORD }}`,
`_TOKEN`, `_SECRET`, `_KEY`, `_PWD` and the like) literal,
and so does verify: these values go into the report, the console and
Athena's query history.

The region is the first of: `binding.location.region`, then `binding.region`
(a template still unresolved is passed over, as `fluid apply` passes over a
region value that is not a region code), `AWS_REGION`, `AWS_DEFAULT_REGION`,
and the region boto3 resolves from the AWS config profile. The target line names the source when it is not the binding,
for example `demo_bronze.customer_subscriptions (Glue + Athena, eu-north-1 from
the AWS config profile)`, and the JSON report records it as
`athena.region_source`.

Where Athena writes the query result, first match wins:

1. The workgroup has managed query results, or enforces its own output
   location: the workgroup's. Athena ignores the client's choice there.
2. `--athena-output-location` / `FLUID_ATHENA_OUTPUT_LOCATION`.
3. The workgroup's configured output location.
4. `s3://<binding bucket>/.fluid/athena-results/`. The leading dot keeps the
   files out of any Hive table listing over the bucket.

A location inside the table's own prefix (the Glue table's location or the
binding's) would put Athena's result files among the table's data. Whoever chose
it: an override or default there is refused; a workgroup that enforces one is
refused before the query starts, because Athena would not honour another; a
workgroup location there that is not enforced is replaced by the binding-bucket
default, with `athena.output_location_note` saying why. Each run leaves Athena's result objects (a
one-row CSV and its `.metadata`) at the location used; an S3 lifecycle rule on
the prefix expires them. The JSON report records the location used and
why (`results.<expose>.athena.output_location_source`: `workgroup-managed`,
`workgroup-enforced`, `override`, `workgroup` or `binding-bucket`).

When the result goes to the binding-bucket default and the binding declares a
KMS key (`binding.encryption`), the query asks Athena to encrypt the result
with that key (`ResultConfiguration.EncryptionConfiguration`, `SSE_KMS`), and
the report records it as `athena.output_encryption`. That location is
forge-cli's own; one chosen by the workgroup or the override keeps its own
encryption settings. When `fluid apply` writes a lifecycle configuration for
the bucket (retention with `expire: true`), the configuration replaces every
rule on the bucket, so it carries a rule for `.fluid/athena-results/` too,
expiring the result files at the shortest retention declared on the bucket.

boto3 comes from the `aws` extra: `pip install 'data-product-forge[aws]'`.
Without it the check is an error that names the extra.

## IAM

The identity `fluid verify` runs as needs, with the region, account, bucket,
database and table replaced by the binding's:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AthenaCountQuery",
      "Effect": "Allow",
      "Action": [
        "athena:GetWorkGroup",
        "athena:StartQueryExecution",
        "athena:GetQueryExecution",
        "athena:GetQueryResults",
        "athena:StopQueryExecution"
      ],
      "Resource": "arn:aws:athena:eu-north-1:123456789012:workgroup/primary"
    },
    {
      "Sid": "GlueTable",
      "Effect": "Allow",
      "Action": ["glue:GetTable", "glue:GetDatabase"],
      "Resource": [
        "arn:aws:glue:eu-north-1:123456789012:catalog",
        "arn:aws:glue:eu-north-1:123456789012:database/demo_bronze",
        "arn:aws:glue:eu-north-1:123456789012:table/demo_bronze/customer_subscriptions"
      ]
    },
    {
      "Sid": "ReadTheData",
      "Effect": "Allow",
      "Action": ["s3:GetObject"],
      "Resource": "arn:aws:s3:::northwind-demo-lake/bronze/customer_subscriptions/*"
    },
    {
      "Sid": "WriteTheResult",
      "Effect": "Allow",
      "Action": [
        "s3:GetObject",
        "s3:PutObject",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts"
      ],
      "Resource": "arn:aws:s3:::northwind-demo-lake/.fluid/athena-results/*"
    },
    {
      "Sid": "ListBothPrefixes",
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads"],
      "Resource": "arn:aws:s3:::northwind-demo-lake"
    }
  ]
}
```

* `athena:GetWorkGroup` is optional: without it the workgroup's configuration
  is not read and the result goes to the override or the binding's bucket (a
  workgroup that enforces its own location still wins on Athena's side).
* `athena:StopQueryExecution` is used only when the timeout passes or the run
  is interrupted.
* A partitioned table also needs `glue:GetPartitions` on the same resources.
* When the prefix is registered with Lake Formation, add
  `lakeformation:GetDataAccess` and a Lake Formation `SELECT` grant on the
  table.
* When the result goes to a workgroup or override location, grant the
  `WriteTheResult` actions there instead of on `.fluid/athena-results/`.
* With a declared retention, add `s3:GetLifecycleConfiguration` on the bucket.
* With a declared key, add `kms:DescribeKey` on it, and, since the result
  under the binding's bucket is encrypted with it, `kms:GenerateDataKey` and
  `kms:Decrypt`. The `ReadTheData` statement's `s3:GetObject` covers
  `HeadObject`, which reads the encryption without decrypting anything. When
  the prefix is registered with Lake Formation, Athena reads the data with
  credentials Lake Formation vends and the key policy `fluid apply` writes
  lets the Lake Formation role decrypt, so reading needs no KMS permission of
  its own; without registration, reading through Athena needs `kms:Decrypt`
  on the key.
