### Added

- **In a contract from FLUID 0.8 on, `--env` applies the contract's own `environments` block.** With
  `fluid plan --env prod`, and with every other command that takes `--env`, the entry `prod` changes
  the contract as FLUID 0.8.0 says: an object changes member by member, an output is found by its
  `exposeId`, and a list is replaced. The overlay file of the environment comes after it, so the file
  wins. The entry is checked by the schema, and the result as any contract is: by the schema, by
  FLUID's rules and by the regions the contract allows.
- An entry that changes an output the contract does not have stops the command and names the ones
  it has. Without `--env`, `fluid validate` warns of it, and `--strict` fails. So it does for a name
  such as `no`, which YAML reads as false: write it in quotes.
- `load_contract_from_text` and `load_contract_from_dict` take `env` too (`fluid_build.api` 1.6).

### Fixed

- **In a contract from FLUID 0.8 on, an incremental load keeps a position for each place its rows
  go to.** A DuckDB build, and a Meltano build with a Singer target, kept one position for a build.
  A second environment in the same folder, or an output that moved, got only the rows that came
  after the last load into the other place, and the run ended with success. Now another place gets
  every row first. Environments that write to one place share its position, and one place written in
  several ways is one place. So are places that differ only in a date, such as
  `loans/2027-01-31/` or `year=2027/month=01/day=31`: each run brings the next rows.
- **Before 0.8 the position stays as it was, and a run that goes on into another place now says
  so,** with the way to load every row there.
- **A run whose file is gone says so.** When the file an earlier run wrote is not there, the load goes
  on from its position, as before, and a warning names the way to load every row again.

### Upgrade notes

- `--env` now changes what a contract of the FLUID 0.8.0 preview deploys, where its `environments`
  block has an entry of that name, `dev` included. 0.58.0 and 0.59.0 applied the base contract and
  warned. Run `fluid plan --tofu --env <name>` first: where the entry names another place, the plan
  makes the new tables and removes the ones that this environment made from the base contract.
  `fluid apply` refuses that without `--allow-data-loss`, and names the state to move away if you
  want to keep them.
- A contract that an entry or an overlay file has changed, as in a plan, a bundle or a catalog, has
  no `environments` block left. A bundle or a plan whose contract still has the entry is refused for
  that environment: make it again. So is one that 0.58.0 or 0.59.0 made for it.
- Without `--env`, an entry is checked by the schema alone. Check each environment with
  `fluid validate --env <name>`: the regions of `sovereignty` are one thing that only this sees.
- In a contract of the FLUID 0.8.0 preview, an incremental load into a place that holds no rows
  yet now reads the whole source, also where the build has loaded into another place before. If the
  path is another one in each run, put the date of the run in it, written as `2027-01-31`, such as
  `{{ env.RUN_DATE }}`: then only the new rows go there. A number for each run, or a year alone,
  makes another place each time.
- In such a contract, a place can hold rows that neither a position nor a run record of the folder
  explains. The load then goes on after the greatest value there. Where it cannot look, it goes on
  from the last position of the build, as before. A warning names the way to start anew. One object
  in a bucket, which a load replaces whole, is not written then: the run stops. So it does for the
  object of a new date that holds rows already.

### Known issues

- **An environment cannot take a member away.** Where an entry, or an overlay file, names another
  platform than the contract, the members of the contract's `location` stay, and `fluid validate`
  stops at one that the other platform does not read, such as the `path` of a local file beside a
  Databricks table. For a file on your computer beside a table on AWS or Databricks, let the contract
  name the cloud and the entry `dev` the file. A `project` on Google Cloud and an `account` of
  Snowflake stop that too.
- The preview's schema asks for a whole `binding` in an entry: its `platform`, its `format` and a
  `location`, also where only one of them differs.
