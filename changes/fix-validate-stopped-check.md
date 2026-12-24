### Fixed

- **`fluid validate` reports a check that stopped.** An unexpected error in the Glue table layout,
  GCP binding, vector binding, packaging, metadata consistency, semantic model or composition rule
  check was logged with `--verbose` only, and the contract was reported valid, although the
  command that builds from it can fail on the same error later. It is an error finding now
  (`ERR_CONTRACT_CHECK_FAILED`). It names the check and the kind of the error, and for the Glue
  layout the expose.
- **A block of the wrong shape is a schema error.** On some shapes, such as `sovereignty: EU` or an
  expose with `policy: null`, `fluid validate` stopped with `cli_unhandled_exception` and listed
  no schema error.
