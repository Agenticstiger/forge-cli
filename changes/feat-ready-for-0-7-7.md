### Added

- **`fluid validate` notes the experimental parts of FLUID 0.7.7.** A contract that names 0.7.7
  and uses any gets one line that names them, such as upkeep of Iceberg tables, and says that the
  promise that later versions accept them does not cover them. A note, not a warning, also with
  `--strict`. `--verbose` adds where each part is used, and in `--format json` the note's entry in
  `issues` has `parts`: each part's `name`, the `pointer` of its first place and
  `further_places`. Contracts of 0.7.1 to 0.7.6 get the output they got before.
- **An editor schema for FLUID 0.7.7**, `fluid-authoring-schema-0.7.7.json`, beside the one for
  0.7.6.

### Changed

- **Breaking: a dbt build stops when the project's `profiles.yml` names a server that you have
  not chosen.** 0.56.0 warned about it; now the run stops before dbt starts. The same holds for
  `dbt-cloud.tenant_hostname` when dbt's artifact upload is switched on, and for a `profiles.yml`
  that cannot be read. If the server is yours, do one of two things in the shell or CI
  environment that runs the build:
  - write the whole value as one variable in `profiles.yml`, such as
    `host: "{{ env_var('WAREHOUSE_HOST') }}"`, and set `WAREHOUSE_HOST` there (not in a `.env`
    file of the project), or
  - add the server to `FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST`; the message gives the entry
    where it can read the server's name.

  `dbt-cloud.tenant_hostname` in `dbt_project.yml` can be written as one variable in the same way.
- `fluid init --template` and the bundled blueprints write contracts of the default FLUID version
  (0.7.6) instead of 0.7.5 and 0.7.4. Nothing to do.

### Fixed

- **`fluid import meltano`, `singer`, `airbyte` and `dlt` write a valid contract whatever the
  names are.** A space or a letter such as `ü` in a name went into the contract's id, which
  `fluid validate` then refused; it becomes `_`. A missing or numeric name in the source no
  longer stops the import.
