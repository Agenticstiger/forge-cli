### Added

- **`fluid generate artifacts` and `fluid ship` take the version of each standard they
  write.** `--odps-lf-version` for the Linux Foundation ODPS (`--emit opds`: `4.1` or
  `4.2`), `--odps-bitol-version` for Bitol's ODPS (`--emit odps-bitol`: `v1.0.0` or
  `v1.1.0`) and `--odcs-version` for ODCS (`--emit odcs`, and the contract written beside
  each Bitol output port: `3.1.0` or `3.2.0`). A version no exporter writes, named by an
  option or by the `ODPS_VERSION` or `ODPS_API_VERSION` pin of a standard the run writes,
  is refused before anything is read, cleared or written, with exit code 2 and the event
  `odps_lf_version_unsupported`, `odps_bitol_version_unsupported` or
  `odcs_version_unsupported`, each naming the versions it does write. `fluid ship` reads
  a pin when its stage 3 runs and its emit list (`--emit` or `$GENERATE_EMIT`) writes that
  standard. An option or a variable that is blank is no choice at all, on
  `fluid generate artifacts` and on `fluid ship` alike.
- **ODPS 4.2.** The exporter writes the 4.2 shape of the Linux Foundation specification
  and the schema it checks it against is the file the specification publishes at
  `https://opendataproducts.org/v4.2/schema/odps.json`, vendored byte for byte and pinned
  by hash. A 4.2 document names its data access interfaces and data contracts in
  profiles: the first expose is the required `default` profile, every data access item
  states its `outputPortType`, and each item points by `contract.$ref` at the ODCS data
  contract of its expose (`product.contract` holds the id the ODCS export gives it, the
  type `ODCS` and the ODCS version written). `format` also reads `JSONL` and `Parquet`,
  and `compression` states `none`, `gzip` or `zstd` when the binding states one. An expose
  whose location says none of file, SQL or API has no profile in a 4.2 document, because
  4.2 requires the type and the contract does not state one.

### Changed

- **Stage 3 writes the newest version of each standard unless told otherwise:** ODPS
  4.2, Bitol ODPS `v1.1.0` (with the top-level `type`, written from
  `metadata.productType`) and ODCS 3.2.0. An operator's pin still wins over the newest:
  `ODPS_VERSION` for the Linux Foundation ODPS and `ODPS_API_VERSION` for Bitol's. Every
  other command keeps its default (`fluid generate standard`, `fluid odps export`,
  `fluid odcs export`, the Data Mesh Manager publish): they write ODPS 4.1, Bitol
  `v1.0.0` and ODCS 3.1.0 until asked for another version. `fluid generate standard
  --format odps-v4.1` writes 4.1 whatever `ODPS_VERSION` says, as its name states.
- **Stage 4 reads each document by the version it declares.** `fluid validate-artifacts`
  checked every Bitol ODPS document against the `v1.0.0` schema; it now reads `v1.1.0`
  against its own, and a Linux Foundation ODPS document against the schema of its
  `version`. `fluid odps validate` does the same for a Linux Foundation ODPS file: it reads
  the version the document declares (4.1 or 4.2) and names it in its report.

### Upgrade notes

- A catalog that validates only the earlier versions keeps working with
  `--odps-lf-version 4.1 --odps-bitol-version v1.0.0 --odcs-version 3.1.0` on stage 3
  (and on `fluid ship`). `ODPS_VERSION=4.1` and `ODPS_API_VERSION=v1.0.0` in the
  environment of the pipeline pin the two ODPS documents the same way; ODCS has no
  environment pin, so `--odcs-version 3.1.0` is what keeps it at 3.1.0. ODCS 3.2.0 reads
  `relationships` with more than two parts, `synonyms` and the Iceberg server type
  natively; a document written at 3.1.0 keeps what 3.1.0 cannot state in `fluidExtras`.
- No document is converted between versions: each export writes the version asked for,
  from the contract.
