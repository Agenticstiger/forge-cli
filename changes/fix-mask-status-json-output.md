### Fixed

- **The JSON of `fluid doctor --json`, `fluid doctor --env --json` and `fluid doctor --scope --json`
  masks registered values and `key=value` secrets in its strings,** as the console masks what it
  prints. The default document quotes the text of the errors of the run secrets file and of the
  stores it asked, `--env` the values of the environment it reads, and `--scope` the text of its
  findings.
- **The `docs_url` of a `forge.error` event is masked** with the same redactor as the other fields
  of the event.

### Upgrade notes

- A string in these documents that holds a value the process knows as a secret, a `key=value`
  secret, a password in a URL or a token-shaped value reads `***REDACTED***` in its place, and a path
  that has a `key=value` segment is masked from that segment on. The keys, the fixed names of the
  vault auth method (`token:BAO_TOKEN`) and the other values are unchanged.
- An unrecognised `FLUID_STORE_BACKEND` is quoted as it is written in the `backend` and `status`
  fields of `store_backend`, not folded to lower case.
- A registered value of fewer than 6 characters is not masked, as in the console's output. A URL in
  `FLUID_STORE_ROOT` or `FLUID_STORE_PATH` is shown as written in `store_backend.location`, with its
  password masked, instead of with its `//` folded.
