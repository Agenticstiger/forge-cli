### Fixed

- **A URL password in a contract key or a declared file path is masked in three messages.**
  The `--format json` name-clash refusal of `fluid bundle` and the issue `fluid validate` reports
  for an OpenAPI `$ref` that leaves its document show the JSON pointer with each key masked. The
  text of a failed local read in `fluid verify` names the file as it is declared, and the
  `user:password@` part of a declared path is masked wherever the reader quotes it.

### Upgrade notes

- A key or path that holds `user:password@` reads `user:***REDACTED***@` in these messages. A
  pointer key that matches another credential pattern is masked as the console masks it, and a URL
  path that the reader quotes as `scheme:/...` is shown as declared. Any other pointer or path is
  printed as written.
