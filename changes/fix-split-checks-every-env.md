### Fixed

- **`fluid split` leaves every environment as it was, or changes nothing.** It checked the contract
  without an environment only: where an overlay refers to a value inside a part that moves, it said
  that it was done and `fluid bundle --env dev` failed after it. Each environment with an overlay
  beside the contract that is written is now checked too, and the split is taken back when one would
  change. An environment that did not compose before is named, and does not stop the split.
- `fluid split` moves a build or an expose whose text ends in blanks. It refused such a contract with
  the default parts.
- `fluid split` splits JSON indented with tabs in a file that is not named `.json`, `.yaml` or `.yml`,
  and says which folder it cannot read. Both ended in an unexpected error.
- `fluid split --dry-run` refuses an `--out` that is a file, or lies below one, as the real run does.
