### Added

- **`fluid diff --baseline` says when a breaking change comes at a version that does not announce
  it.** Beside the breaking changes of an expose it adds `version_not_bumped` (breaking) when the
  expose's `version` did not rise by a major step, and the same for the contract's own `version`
  (0.7.7) when both contracts state one. Below `1.0.0` a higher minor version is enough. An
  expose with a breaking change and no `version` in either contract gets the line
  `version_not_stated` (info). No comparison that passes `--fail-on-breaking` today fails for its
  version: the lines appear only where something else broke.
