### Added

- **`fluid ship --release-dir DIR --sign` signs the sealed release, and `fluid apply DIR
  --require-signed` requires the signature.** `release.json` pins the plan, the bundle and the
  identity by digest, so a verified release proves it is self-consistent, and it does not show who
  made it: anyone who can write the folder can seal a different release that is just as
  consistent. `--sign` signs `release.json` with cosign (keyless, or `--sign-key REF`) into one
  Sigstore bundle, `release.json.sigstore.json`, beside it, before the folder is put in place; a
  run that cannot sign publishes nothing. `fluid apply DIR --require-signed` then checks that
  signature for the signer it is given, a key (`--verify-key REF`) or a keyless signer named by
  its identity and its issuer together (`--certificate-identity` or `--identity-regexp`, with
  `--certificate-oidc-issuer` or `--oidc-issuer-regexp`; one of the two alone is refused, and so
  is an expression that matches any text), before it reads anything else of the release. The plan,
  the bundle and every other file are then checked against the signed `release.json` as before,
  and a digest that does not match after a good signature is still a refusal. There is no
  exemption by environment. Both flags are off by default, and a release written or applied
  without them is unchanged. `--signing-config FILE` (ship) and `--trusted-root FILE` (apply)
  name a Sigstore of your own. Sign and verify with the same cosign major version.
- **`fluid ship --sign` with `--release-to` is refused**, because `--release-to` does not upload
  `release.json.sigstore.json` and the release it published would be unsigned.

### Security

- **Signing with a key no longer writes to the public Sigstore transparency log.** `--sign-key` of
  `fluid ship`, `fluid bundle --sign`, `fluid runs receipt record --sign` and `fluid runs deploy
  --sign` signed with cosign's
  default services, which put the signature, the key's hint and the file's digest in the public
  log and asked its timestamp authority, for good. Signing with a key now passes cosign 3 a
  signing config that names no service (cosign 2: `--tlog-upload=false`), and checking a
  key-signed file passes `--insecure-ignore-tlog`, so a keyed run asks no Sigstore service. Keyless
  signing is the public Sigstore by design, which records the signer's identity and the file's
  digest, and the help text now says so.

### Upgrade notes

- A bundle or receipt signed with a key from now on carries no transparency-log entry or
  timestamp, and is checked by the key alone: forge checks a key with `--insecure-ignore-tlog`, so
  a keyed signature made offline verifies everywhere and leaves no log record to monitor. A plain
  `cosign verify-blob --key` (which requires a log entry) and an older forge refuse such a bundle:
  pass `--insecure-ignore-tlog`. Files signed before keep their entries and still verify. To keep
  a log entry for a keyed signature, pass `--signing-config` with a config that names one
  (`fluid ship`).
