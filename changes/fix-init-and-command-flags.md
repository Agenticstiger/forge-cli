### Fixed

- **Ctrl-C exits 130 from every command.** `fluid policy-apply`, `fluid schedule-sync` and parts of
  `fluid apply` exited 1, so `fluid ship` recorded an interrupted stage as failed. It records it as
  unknown now.
- **`fluid product-new` writes a contract that `fluid validate` accepts.** It had no expose.
- `fluid auth login azure` is no longer refused as an unknown infrastructure provider, and
  `fluid auth login gcp` no longer says that it needs `--project`.
- **`fluid init --discover` connects to Postgres and MySQL again.** It stopped before it connected,
  with "Unknown secret storage found: 'local_file'".
- **`fluid init --discover sqlite:///library.db` works.** The error listed sqlite as supported and
  refused it. The file is opened read-only and never created.

### Upgrade notes

- After an interrupted `policy-apply` or `schedule-sync` stage, `fluid ship` asks for
  `--acknowledge-inspected` before it runs that stage again, as it does for `apply`. A script that
  tests for exit code 1 after Ctrl-C has to expect 130.
