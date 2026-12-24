### Changed

- **A load into BigQuery refuses when nothing names the project.** With no project in the binding
  or in `GOOGLE_PROJECT`, `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT` or `CLOUDSDK_CORE_PROJECT`, the
  client took the project that the credentials belong to. The build now stops before it reads its
  source and says what to set. This holds with `BIGQUERY_EMULATOR_HOST` too. `fluid verify`, which
  only reads, is unchanged.

### Upgrade notes

- If your loads relied on the project of your credentials, set `GOOGLE_CLOUD_PROJECT` or
  `binding.location.project`.
