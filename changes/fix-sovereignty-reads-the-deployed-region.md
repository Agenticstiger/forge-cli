### Fixed

- **`fluid generate iac` and `fluid apply` ask the contract's sovereignty policy about every
  expose of the cloud they build for,** Snowflake included, as `fluid validate` and `fluid plan`
  do. When the AWS exposes name several regions or none, the module goes to the region of the
  shell (`AWS_REGION`, then `AWS_DEFAULT_REGION`, then the profile), so that one is checked too.
  A region that cannot be read there is a warning.
- **With both set, `AWS_REGION` decides over `AWS_DEFAULT_REGION` in the AWS plan and its
  policy check,** as it does for the OpenTofu provider. The AWS planner read them the other way
  round. A generated Airflow DAG still reads `AWS_DEFAULT_REGION` first.

### Upgrade notes

- With a `strict` policy (the default), `fluid generate iac` and `fluid apply` refuse an AWS or
  Snowflake expose of the cloud they build for that names no `binding.location.region`, as
  `fluid validate` and `fluid plan` already do. Write the region on each of these exposes. For
  Snowflake it is the region the account is in, the same on every expose, and the module then
  checks the account against it. Where a bucket or an external volume is, is not checked.
- With a `strict` policy they also refuse such an expose whose region is not in `allowedRegions` or
  not in the `jurisdiction`, and regions of several jurisdictions where the policy allows no
  transfer between them, as `fluid validate` already does.
- A region in `deniedRegions` is refused under `advisory` and `audit` too, for each of these
  exposes.
- When the AWS exposes name several regions or none, `fluid generate iac`, `fluid apply` and
  `fluid diff` also refuse a shell whose region the policy blocks, with exposes that are all
  allowed too. Set `AWS_REGION` to an allowed region there.
- `fluid diff` stops before it compares when the policy refuses any expose of the compared
  cloud. It did so on GCP, and on AWS for the first expose. The exit code is 1, as for drift with
  `--exit-on-drift`; the error `SovereigntyViolationError` tells them apart.
