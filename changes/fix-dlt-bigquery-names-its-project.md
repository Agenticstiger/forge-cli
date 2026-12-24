### Changed

- **dlt and Meltano builds make their BigQuery dataset in the region of the binding.** A dataset that
  is not there yet they create in `US`, unless they are told another place, and forge did not hand
  them the region of the binding.
- **A dlt build into BigQuery writes into the project of its binding.** With
  `properties.dlt.destination: bigquery` it did not read `binding.location.project`. With the platform
  `bigquery` it took `GCP_PROJECT`, `GOOGLE_CLOUD_PROJECT`, `BIGQUERY_PROJECT` or `PROJECT_ID`, then
  the project of the credentials; with `gcp`, only that one. Now it is the binding's, then the
  variables that OpenTofu reads, in its order (`GOOGLE_PROJECT`, `GOOGLE_CLOUD_PROJECT`,
  `GCLOUD_PROJECT`, `CLOUDSDK_CORE_PROJECT`), then `GCP_PROJECT`, `BIGQUERY_PROJECT` and `PROJECT_ID`.
  When none names one, the build stops before it opens its source and says what to set.
- A dlt or Meltano build whose BigQuery outputs are in different projects or regions is refused: all
  its rows went where the first one is.
- What forge sets for dlt is taken back when the build ends, so a script of a later build does not
  find it.

### Upgrade notes

- **Check where your datasets are** if a dlt or Meltano build loads into BigQuery and your data must
  stay in a region. This command shows a dataset with its location:

  ```bash
  bq show --format=prettyjson <project>:<dataset>
  ```

  dlt's dataset is `properties.dlt.dataset_name`, or `fluid_acquire` when the build names none; dlt
  makes it itself, and for some loads a second one, `<dataset>_staging`. The one a Meltano build
  writes to is the binding's, which `fluid apply` creates in its region first, or `dataset` in
  `properties.meltano.target_config` for the platform `gcp`.

  BigQuery cannot move a dataset, and it runs a load only where the dataset is. So a build whose
  binding names another region fails on the old dataset. Load into a new one and delete the old one
  when you do not need it any more:
  - dlt: a new `properties.dlt.dataset_name`.
  - Meltano: another `binding.location.dataset` for the platform `bigquery`, another `dataset` in
    `properties.meltano.target_config` for `gcp`.

  To keep the old place, set `DESTINATION__BIGQUERY__LOCATION` for dlt, or `location` in
  `properties.meltano.target_config`, which wins now over `BIGQUERY_LOCATION`. For a dlt destination
  with a name of its own, that name stands in the variable instead of `BIGQUERY`.
- A dlt build into BigQuery can write into another project than before: the binding's, or the one of
  `GOOGLE_PROJECT` or `GOOGLE_CLOUD_PROJECT` where `GCP_PROJECT` names another. To stay with the old
  one, set `DESTINATION__BIGQUERY__PROJECT_ID`, or `project_id` under `[destination.bigquery]` in dlt's
  own files. The `project_id` of dlt's credentials does not choose the place any more.
- In a new project, region or dataset, a dlt build that loads incrementally begins again and loads
  all rows. Its working folder is now `.fluid/dlt/<product>/<build>/bigquery-<id>`, one for each place.
  In a place it wrote to before, dlt goes on from the state it stored there. If you set
  `DLT_DATA_DIR` yourself, or switched off `restore_from_destination`, set a new
  `properties.dlt.pipeline_name` when the place changes.
