### Fixed

- **`fluid verify` masks the whole password of a URL in a declared location, also one that holds a `/`, a `?`
  or a `#`.** The message for a file that is missing, is a folder or cannot be read, and the path in the
  report, name the location without it. A password that holds an `@` before one of these marks is masked up to
  that `@`, where a URL ends its login: write the mark percent-encoded there.
