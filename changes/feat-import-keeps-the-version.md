### Changed

- **`fluid import` over a contract that is there keeps its FLUID version.** Where the file an
  import writes names a `fluidVersion`, the contract is proposed for that version: its DAG and
  task ids, how it holds a password, and the rest. The same import run again after an upgrade
  writes what it wrote before, and `--check` of `fluid import airflow` and `pyspark` compares each
  contract with a proposal for its own version. `--force` keeps the version too, and says so: to
  change it, write the version in the contract and run the import again with `--force`. This holds
  for the importers that forge-cli ships, `fluid odcs import` and the directory scan included. A
  plugin is not told the version. For `fluid odcs import`, a version that the document records
  wins over the one of the contract that is there.
- A new file declares the default version. So does a contract that cannot be written for the
  version the file names: one this release does not know, 0.8.0 and later, and one too old for
  what the source holds, such as dbt relationships. `fluid odcs import` also writes the default
  version where the file's version has no field for something the document says, such as a column
  quality rule, and a line names it.
