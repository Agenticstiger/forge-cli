### Fixed

- **dbt runs in the location of your BigQuery datasets.** The `profiles.yml` of a
  generated dbt project said `location: US`, whatever the contract says, and the profile
  that `fluid apply` writes itself did not read the binding. BigQuery then did not find a
  dataset in another region, and dbt created a missing one in the US. Both profiles now
  take `execution.runtime.resources.location`, else the region that the module of
  `fluid apply` gives the datasets of the build's tables
  (`exposes[].binding.location.region`), else `GCP_REGION`, else `US`. With
  `fluid apply --env <name>`, dbt gets the location of that overlay. A build whose
  datasets are in several locations stops and says what to do.
- **A dbt build stops when two exposes of one dataset disagree about its region.**
  `fluid apply` creates a dataset in the region that the first expose in it names, or in
  `US` when that one names none. The region of a later expose is not used. If a later
  expose names another region than the dataset gets, the build now stops before dbt
  starts. It is enough that the first expose names the region.
- Both stops need a profile that `fluid apply` writes, or a generated one that reads
  `FLUID_DBT_LOCATION`. `execution.runtime.resources.location` on the build lifts them.

### Upgrade notes

- Generate a dbt project for BigQuery again to get the new `profiles.yml`
  (`fluid generate transformation --overwrite`), or write the location of your datasets
  into the file. A generated file now reads `FLUID_DBT_LOCATION` first. `fluid apply`
  sets it for dbt. Set it yourself when you run dbt on its own for another environment.
- Where `fluid apply` writes the profile, a region in the binding now wins over
  `GCP_REGION`. If your datasets are not in the binding's region, set
  `execution.runtime.resources.location` on the build. If the binding names no region,
  `GCP_REGION` still decides where dbt runs. `fluid apply` creates the dataset in `US`
  then, so it warns when `GCP_REGION` is another place.
- If a dbt build now stops because two exposes of one dataset disagree, name the same
  `binding.location.region` on both. BigQuery cannot move a dataset: name the region it
  is in, or copy the data to a new dataset.
