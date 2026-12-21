### Fixed

- **`--identity-regexp` and `--oidc-issuer-regexp` of `--require-signed` refuse a POSIX character
  class and the bracket forms Python and Go may read differently.**
  - Cosign reads the expression as Go does, where `[[:print:]]` is any printable character.
    `^[[:print:]]+$`, `^[^[:space:]]+$` and `^[a[:digit:]]+$` are refused, with exit 2.
  - So are `[a&&b]`, `[a||b]`, `[a~~b]`, `[a--b]` and a `[` that opens a set. Write the range
    instead, for example `[A-Za-z]`, or escape the character.
  - The message names the construct and does not repeat the expression. An expression Python
    cannot compile (a Go-only form such as `\pL` or `\Q..\E`, or a repeat that is too large) is
    refused the same way.
  - An ordinary anchored expression, an escaped bracket (`\[:print:\]`) and a `]` that opens a set
    are accepted as before.

### Upgrade notes

- A signer expression written with a POSIX class such as `[[:alpha:]]`, or with `[a&&b]`,
  `[a||b]`, `[a~~b]`, `[a--b]` or a `[` that opens a set, is refused with exit 2: write the range,
  or name the signer exactly with `--certificate-identity` and `--certificate-oidc-issuer`.
