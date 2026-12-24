### Fixed

- **`fluid rollback` without `--snapshot` restores the newest snapshot.** It looked for the time
  under another name than the apply had recorded it, so it restored the oldest one, and
  `fluid rollback --list` showed no time.
- **`fluid rollback` says what it can restore.** Its help and messages told that `fluid apply
  --mode replace` records a snapshot. No apply does that today: the clouds apply through OpenTofu,
  and the local provider takes none. The command restores what an earlier release recorded in
  `.fluid/rollback-state.json`.
