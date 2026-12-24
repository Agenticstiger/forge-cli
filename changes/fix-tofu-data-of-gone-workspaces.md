### Fixed

- **OpenTofu data of deleted temporary workspaces no longer piles up in the user's cache.**
  forge keeps the providers and the recorded backend of each workspace in
  `~/.cache/fluid/tofu-data`, and never removed one, so every workspace in a temporary
  folder left its folder behind. After a `tofu init` that worked, at most once a day,
  forge now removes those whose workspace was deleted from a temporary folder and that
  nothing used for 7 days. A workspace anywhere else keeps its folder, and so does one
  where `tofu workspace select` was used.
  `FLUID_TOFU_DATA_KEEP_DAYS` sets the days, and `0` keeps everything.

### Added

- **`fluid doctor --verbose` shows what the OpenTofu data folders take**: their number
  and size, which are removed by themselves and which are kept.

### Upgrade notes

- Folders in `~/.cache/fluid/tofu-data` from earlier releases do not say which workspace
  they belong to, so forge only counts them, until their workspace is used again. A
  workspace made again at the path of a removed folder starts as on a new machine: it
  installs its providers, and does not know which backend was used there before.
