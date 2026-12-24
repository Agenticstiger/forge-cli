### Fixed

- **The Google Cloud module holds nothing for an expose on another platform.** `binding.format` was
  read before `binding.platform`, so an expose on `local`, `aws` or another platform with the format
  `iceberg`, `gcs_bucket`, `bigquery_table`, `bigquery_view` or `pubsub_topic` got a resource in
  Google Cloud. A local Iceberg table with a `location.bucket` got a Cloud Storage bucket of that
  name, in the US where the binding names no region. An expose that names no platform is unchanged.
  Its data can still lie in a bucket or a dataset that a grant of the contract opens. A grant that
  would reach an expose it does not name is refused as before, and so is a grant that would read past
  the `columnRestrictions` or `rowFilters` of such an expose (`gcp-grant-bypasses-limits`).

### Upgrade notes

- If an earlier apply made such a resource, the next plan removes it, and `fluid apply` stops
  without `--allow-data-loss`. With it, a bucket is removed with everything in it, unless its
  binding has a `location.path`: such a bucket has to be empty first. To keep a resource, take it
  out of the state with `tofu state rm` before the apply, a table together with its dataset.
