### Changed

- **Breaking: `fluid import airbyte`, `singer` and `meltano` write a password as `secretRef`, and
  the contract does not validate until you allow the secret.** An import now declares FLUID
  0.7.7, which holds no password in the contract: it writes `secretRef: env://PASSWORD` where it
  wrote `password: '{{ env.PASSWORD }}'`. For a host other than this machine, `fluid validate`
  then fails until the operator allows that secret to be sent to that host. A script that runs an
  import and then `fluid validate` or `fluid apply` now stops: set
  `FLUID_ACQUISITION_SECRET_REF_ALLOWLIST` to the line the import prints.
- **Breaking: `fluid import airflow` and `pyspark` record a DAG id and a task id as Airflow
  spells them, and `--check` reports drift on contracts imported before.** Where a DAG id or a
  task id has a capital letter, an earlier import recorded it in lower case. `fluid import ...
  --check` now ends with exit code 1 for a changed DAG id, and with `--strict` also for a changed
  task id. In each such contract, write `fluidVersion: 0.7.7` and the ids as Airflow spells them.
  Running the import again with `--force` does the same, but replaces what a person wrote. A
  scheduler treats a DAG with a new id as a new DAG.
- **Breaking: running an import again over a contract that an earlier release wrote now stops.**
  The contract differs in its `fluidVersion`, so `fluid import` writes nothing and ends with exit
  code 1. Name another file with `--out`, or pass `--force` to overwrite it.
- **FLUID 0.7.7 is the default version.** It is no longer a preview. `fluid init`, `fluid forge`,
  the templates and blueprints, `fluid market --instantiate`, `fluid product-new`, `fluid demo`
  and `fluid import` now write `fluidVersion: 0.7.7`, and `fluid version` shows it as the default.
  The example in the errors of `fluid validate --format json` and the contract reference of the
  bundled authoring skill name it too.
- **A new contract whose quality gates name no `onError` now lets the run go on.** From 0.7.7 on
  such a DuckDB build writes the record that fails a gate of severity `error` to the dead-letter
  file and ends with exit code 0. In a contract of 0.7.6 the same build ends with exit code 1.
  Set `onError` to have the same result in every version.
- `fluid odcs import` of a contract that records no FLUID version declares 0.7.7, and writes the
  source's version as the contract's own `version` too.

### Upgrade notes

- Contracts that name a version keep it and are read as before. A contract without
  `fluidVersion` is refused by `fluid validate`, `plan` and `apply` as before.
- To stay on 0.7.6, write `fluidVersion: 0.7.6` in the contract. In a contract from
  `fluid import airbyte`, `singer` or `meltano`, also replace `secretRef: env://PASSWORD` with
  `password: '{{ env.PASSWORD }}'`: with `secretRef`, 0.7.6 asks for the same allowlist entry.
