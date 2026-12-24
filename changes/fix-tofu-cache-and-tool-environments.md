### Changed

- **`fluid apply --ensure-opentofu` downloads OpenTofu once.** The verified archive is kept in
  `~/.cache/fluid/opentofu/archives` and checked again before each use, so a new process no longer
  downloads it when the folder it is installed in is not on `PATH`.
- **cosign no longer gets sign-ins it never reads.** `fluid bundle --sign` and the other commands that
  run cosign leave out forge's own settings (`FLUID_*`) and the credentials it knows of model providers,
  data platforms and data catalogs. What a key service, a registry or a CI identity needs still reaches it.

### Fixed

- **`fluid_build.engine` forgets a store token at the end of the call that was handed it,** as it
  already does with the other secrets of a call.
