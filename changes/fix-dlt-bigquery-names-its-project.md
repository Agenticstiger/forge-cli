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
- A dlt or Meltano build whose BigQuery outputs are in different projects or regions is refused:
  all its rows went where the first one is. A project or a region that the build's own settings name
  is not compared.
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
    `properties.meltano.target_config` for `gcp`. If the build loads incrementally, first remove
    `.fluid/runs/<product>/<build>/cursors/`: Meltano goes on from the position kept there, and only
    newer rows would arrive in the new dataset. Check the rows there before you delete the old one.

  To keep the old place, set `DESTINATION__BIGQUERY__LOCATION` for dlt, or `location` in
  `properties.meltano.target_config`, which wins now over `BIGQUERY_LOCATION`. For a dlt destination
  with a name of its own, that name stands in the variable instead of `BIGQUERY`.
- A dlt build into BigQuery can write into another project than before: the binding's, or the one of
  `GOOGLE_PROJECT` or `GOOGLE_CLOUD_PROJECT` where `GCP_PROJECT` names another. To stay with the old
  one, set `DESTINATION__BIGQUERY__PROJECT_ID`, or `project_id` under `[destination.bigquery]` in dlt's
  own files. The `project_id` of dlt's credentials does not choose the place any more.
- An Airflow DAG from `fluid generate schedule` does not hand the `DESTINATION__...` variables to the
  build. Name them in `FLUID_DAG_ENV_PASSTHROUGH` on the worker, or use dlt's own files.
- dlt's working folder for BigQuery is now `.fluid/dlt/<product>/<build>/bigquery-<id>`, one for each
  project, region and dataset. **An incremental load goes on where it was** when these three stay the
  same: dlt fetches its position from its tables `_dlt_pipeline_state` and `_dlt_loads` in the
  dataset. If somebody has deleted these tables before the upgrade, the first run loads all rows. So
  does a run in another place, or after the dataset itself was deleted.
- When a run before the upgrade left rows that it did not load, the build stops and says which folder
  to move or to delete.
- With dlt's `restore_from_destination` switched off, a build stays in the folder it had and loads
  what is left there, because its position is nowhere else. Without a folder of its own it stops when
  another dlt build of the product has one: the later builds of one `fluid apply` worked in the folder
  of the first. It says what to copy, or what to create when the build never ran.
- If a build still works in its old folder and you switch `restore_from_destination` on, run it once
  alone with `DLT_DATA_DIR` set to that folder, so that dlt stores the position in the dataset:
  `fluid apply contract.fluid.yaml --mode amend-and-build --build-id <build>`.
- In an old folder, or with a `DLT_DATA_DIR` of your own, set a new `properties.dlt.pipeline_name` when
  the project, region or dataset changes, or only newer rows arrive there.
