### Changed

- **Breaking: no command acts on a contract that this version of Forge does not know.** A
  `fluidVersion` of 0.7 or later that Forge has no bundled schema for (for example `"0.7"`,
  `"0.7.0"` or `0.8.0-preview.1`), and any `requiredExtensions` entry, now stop the run with exit
  code 1 before anything is built, published, served, granted or deleted
  (`fluid diff --baseline` exits 2, as for any contract it cannot compare). This also holds after
  `fluid validate` has downloaded a schema of that version. Before, `fluid bundle`, the exports,
  `fluid policy` and others went on, and after a download `fluid apply` built the product. The
  commands that give a verdict (`verify`, `test`, `contract-tests`, `contract-validation`, `diff`,
  `privacy-audit`, `policy check`) refuse too, and so does `api.changelog.compare_contracts`.
  `fluid retention sweep` leaves such a product unswept. `validate`, `docs`, `viz-graph`, `split`
  and `datamesh-manager status` still read the contract, and `validate` adds a note. Contracts of a
  version below 0.7 and contracts without a `fluidVersion` are read as before.
- **A plugin that calls `load_contract_with_overlay` gets the same refusal.** A plugin that only
  reads a contract passes `acts=False`.
- **A preview version is no longer equal to the finished one.** `0.8.0-preview.1` comes before
  `0.8.0`. The checks that a later version brings (merging overlay lists by identity, the rules
  about valid data, the rule groups of `fluid validate`) answer the same for `0.8.0`, `0.8.3` and
  `0.8.0-preview.1`.

### Upgrade notes

- When a run stops with `ERR_CONTRACT_VERSION_UNKNOWN`, upgrade `data-product-forge`, or set
  `fluidVersion` to one of the versions the message lists. Write `0.7.6`, not `"0.7"`.
- When a run stops with `ERR_CONTRACT_REQUIRED_EXTENSION_UNKNOWN`, no version of Forge knows a
  required extension yet: take the entry out only if whoever wrote the contract agrees that the
  part may be ignored.
- A build that reads another product's contract through `consumes[]` or a reference rule is not
  stopped by that product's newer version. It logs one warning that names the file.
