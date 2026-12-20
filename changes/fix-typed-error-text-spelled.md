### Fixed

- **`str(error)` of a typed error spells the characters of the text it quotes that a terminal cannot show safely.** A typed
  error quotes contract text (an expose id, a region, a value), and `fluid generate iac` runs no
  schema check, so the text can hold an escape sequence, a bidi control or a bell. `render` and
  `detail` already spelled each such character (`\x1b`, `\u202e`); `str()`, an f-string, a `%s`
  log line and a Python traceback still wrote the raw text to the terminal. They now spell it too,
  for every typed error class, and so does the whole message of a secret-reference error and of a
  contract login-setting error. The characters spelled are the ones `render` spells: every character that
  Python's `str.isprintable` rejects, which is the controls (escape, bell, C1, delete, a tab and a
  lone carriage return), the bidi and other format characters, and the no-break and other
  separator spaces. Text without such a character, or with line breaks only, comes out byte for
  byte as before. The fields, `args[0]`, `as_json()` and `extras` stay the raw data.
  Text with a character to spell is masked by the secret redactor first, then spelled,
  as `render` already did, so a key-like word in it (`password: ...`) is masked.
- **Messages built from a typed error's fields spell them as well.** The build output of a
  refused build (`what`, `where`, `why`, `fix`), the `error` and `hint` of the refusals that
  `fluid apply` and `fluid plan` raise for a Spark policy or a local planner refusal, the lines
  `fluid validate` prints for a masking the local engine cannot apply, a Spark compile error, a
  schema registry refusal, a credential store refusal, an Iceberg publish refusal, the reference
  file notes of a refused read, a refused declared path in local validation, the verify output
  refusal, the first refusal an import reports, the message and hints of a forge failure, the
  `fluid ship` usage error for an unreachable vault token, the `what` of the log record for a typed
  user error,
  the remedy of a Lakekeeper secret refusal and of a state encryption key refusal, and the
  `error` of the secrets status for a handoff file, a vault and a Secrets Manager lookup (also
  under `--json`).
- **The error panel the command line writes to stderr, and the refusal that `fluid import --check`
  writes, mask registered values and `key=value` secrets.** Each field of a typed error is now
  masked with the redactor the console uses before the panel lays it out, so a caller that writes
  the panel as it is needs no redaction of its own and a value the panel wraps over rows is
  masked as one value.

### Upgrade notes

- Output that carried one of those characters now carries it spelled (`\x1b[2J` instead of the
  screen-clear sequence, `\xa0` instead of a no-break space). That includes the JSON rows of
  `fluid secrets check` and the secrets status: a value that held such a character reads as its
  spelled text. Text without one is unchanged.
- The build output of a refused build and the `fluid secrets check` rows indent every line after a
  line break in a field, so a line break in contract text cannot start a line that looks like the
  next label. A field with a line break printed its next line at the left margin before. The same
  holds for the error panel and the detail text of results and run records. A field that spans
  lines is redacted before its lines are indented, so a secret or a key and its value written
  across a line break is masked, as in a field with a control character; a blank line in such a
  field is dropped.
