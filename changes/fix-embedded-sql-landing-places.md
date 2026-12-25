### Fixed

- **An inline-SQL build no longer writes a local file for an expose that names a place elsewhere.**
  In the modes `amend-and-build` and `replace-and-build`, with exit 0:
  - an `aws` binding with a `location.bucket`, `database` or `table` and no `location.path` became a
    file under `runtime/out`, an Iceberg table among them. It is refused, with the field to
    add;
  - a `location.path` from a variable, such as `{{ env.LAKE }}`, was judged before the variable
    was read. A `gs://` value became a local file of that name and is refused now, and an `s3://`
    value lands in the bucket;
  - a further output of the build on `kubernetes`, `postgres` or another platform the build cannot
    write to was one warning. It is refused, as the first output is. One on `pgvector`, `kafka` or
    `confluent` stays a warning: another stage delivers it.

### Upgrade notes

- For an inline-SQL build, add `location.path` to an `aws` binding that has none, or bind the expose
  as `local` to keep a file on this machine. Take an output that the build cannot write out of
  `builds[].outputs`.
