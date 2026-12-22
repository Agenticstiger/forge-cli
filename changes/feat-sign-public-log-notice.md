### Changed

- **`--sign` says what it publishes.** `fluid runs receipt record --sign` and `fluid runs deploy
  --sign` print one line after a signed write. Keyless signing records an entry in the public
  Sigstore transparency log that cannot be removed, and the line names what it holds: the SHA-256
  of the statement, the signature, and the certificate with the signer's identity (an email
  address or a workload identity, with the OIDC issuer and, for a CI job, details such as the
  repository, workflow, branch and commit). The statement itself is never sent. With `--sign-key`
  the line says nothing was published. The `--sign` help of both commands and of `fluid ship` says in
  one sentence that keyless signing publishes an entry to the public Sigstore log and that
  `--sign-key` publishes nothing; the help of `fluid ship` adds that this holds when `--signing-config`
  is not given. `--json` output is unchanged.

### Upgrade notes

- A signed `fluid runs receipt record` and a signed `fluid runs deploy` print one more line in
  their text output. A script that reads that output line by line should expect it; `--json`
  output has no new field.
