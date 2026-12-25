### Fixed

- **`fluid plan` and `fluid apply` refuse a contract with a cloud expose beside a local one.** One
  apply uses one provider for every expose. When the last expose was on `local`, or with
  `--provider local`, the local provider wrote a BigQuery, Glue or Snowflake table as a file on
  this machine, and the apply exited 0. Both commands now exit 1 with `apply_mixed_providers`, name
  the exposes on each side, and say how to apply each part.

### Upgrade notes

- For such a contract, apply what is on the cloud with `--provider <cloud>`, and move the local
  exposes to a contract of their own. A `data_profile` expose can stay: a profile run writes it. The build modes (`amend-and-build`, `replace-and-build`) are
  unchanged, and so is a contract whose cloud expose is written by something outside forge-cli.
