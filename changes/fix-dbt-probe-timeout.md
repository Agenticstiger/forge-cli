### Fixed

- **A slow local dbt no longer hands the build to Docker without a word.** Before a build,
  `dbt --version` had 10 seconds to say which adapters it has. On a busy machine it took longer,
  and the build ran with the dbt of a Docker image, another version than the one installed. It has
  60 seconds now, and the build stops when that is not enough. When no local dbt has the adapter,
  Docker still runs it, and a warning says so.

### Upgrade notes

- A dbt build on a machine where `dbt --version` takes more than 60 seconds now fails: set
  `FLUID_DBT_PROBE_SECONDS` to a higher number. `fluid doctor` and
  `fluid generate transformation` wait as long for that answer, where they waited 10 seconds.
- To run dbt in Docker on purpose, leave no dbt with the adapter where `fluid` looks: in
  `DBT_EXECUTABLE`, on `PATH`, and beside the Python that runs `fluid`.
