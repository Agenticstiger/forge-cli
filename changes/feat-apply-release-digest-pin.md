### Added

- **`fluid apply RELEASE_DIR --expect-release-digest SHA` applies a release only when it has that
  digest.** The digest is the `identity_digest` that `fluid ship --release-dir` prints when it
  seals a release. It can also come from `FLUID_EXPECT_RELEASE_DIGEST`; the flag wins. Another
  release is refused with exit code 1 before anything is unpacked, also when its signature is good.
  On an input that is not a sealed release, the run is refused with exit code 2. The digest is
  compared with or without `--require-signed`. It names the plan, the bundle and the environment;
  only `--require-signed` checks who sealed them and covers every byte of `release.json`.

### Changed

- **`fluid apply --require-signed` needs `--expect-release-digest`.** A signature proves who signed
  a release, not which release was meant: an older release of the same signer verifies too.

### Upgrade notes

- Add `--expect-release-digest` to every `fluid apply --require-signed`, or set
  `FLUID_EXPECT_RELEASE_DIGEST` for that step. Without it the command stops with exit code 2. Take
  the digest from the run that sealed the release or from its approval, not from the folder you
  apply: a folder always matches its own digest.
- Set `FLUID_EXPECT_RELEASE_DIGEST` only for the step that applies the release. While it is set, a
  `fluid apply` of a contract, a plan or a bundle is refused, and so is the apply stage of
  `fluid ship`. A project `.env` cannot set it.
