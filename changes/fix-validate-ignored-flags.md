### Fixed

- **`fluid validate --probe` is refused.** The flag was read nowhere, so the run reported a
  contract valid whose secrets and source nobody had looked at. The error names the commands that
  check live.
- **`fluid validate` over a workspace takes the flags it ignored.** `--schema-version`,
  `--min-version` and `--max-version` hold for every product, `--format json` prints one result
  per product, `--report` writes them, `--quiet` prints only the products that fail, and
  `--strict` fails a product on any warning. `--show-schema` asks for one contract.
- **`fluid validate <contract> --report PATH` writes the report.** The path was checked and
  nothing was written. A run that stops before it has a result writes why.

### Upgrade notes

- `fluid validate --probe` exits 1: leave the flag out. It never checked anything. To check live,
  run `fluid secrets check <contract> --resolve` for the secrets, and
  `fluid doctor --contract <contract> --operation apply --live` for the identity and the state
  backend.
- `fluid validate --strict` in a workspace fails for a product with any warning, as it does for
  one contract. Only overlay warnings counted before.
