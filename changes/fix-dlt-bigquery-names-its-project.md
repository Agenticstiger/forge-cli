### Changed

- **A dlt build into BigQuery writes into the project of its binding.** With
  `properties.dlt.destination: bigquery` it did not read `binding.location.project`. With the platform
  `bigquery` it took `GCP_PROJECT`, `GOOGLE_CLOUD_PROJECT`, `BIGQUERY_PROJECT` or `PROJECT_ID`, then
  the project of the service account file; with `gcp`, the project the credentials belong to. Now it
  is the binding's, then the variables that OpenTofu reads, in its order (`GOOGLE_PROJECT`,
  `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT`, `CLOUDSDK_CORE_PROJECT`), then `GCP_PROJECT`,
  `BIGQUERY_PROJECT` and `PROJECT_ID`. When none names one, the build stops before it opens its source
  and says what to set.

### Upgrade notes

- A dlt build into BigQuery can write into another project than before: the binding's, or the one of
  `GOOGLE_PROJECT` or `GOOGLE_CLOUD_PROJECT` where `GCP_PROJECT` names another. dlt makes its dataset
  there and starts without the rows and the state it has in the old one. To stay with the old
  project, set `DESTINATION__BIGQUERY__PROJECT_ID`, or `project_id` under `[destination.bigquery]` in
  dlt's own files: what you give dlt itself always wins.
- If the project came from your credentials or from the service account file, name it now.
