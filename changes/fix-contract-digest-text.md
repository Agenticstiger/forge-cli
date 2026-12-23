### Fixed

- **The digest of a contract covers its text as written.** `fluid contract digest`, the check of
  `consumes[].upstreamDigest` and the `digest` of a loaded contract took the text in Unicode NFC
  before.

### Upgrade notes

- A contract whose text is not all in Unicode NFC (a decomposed accent, for example) gets another
  digest once. Run `fluid contract digest` again and set the new value in `consumes[].upstreamDigest`.
  Until then `fluid apply` reports the upstream as changed. Every other contract keeps its digest.
- An upstream that serves its digest (`http_registry` or `catalog`) serves the new value once it has
  computed it with this version. For such a contract, set the pin again then and delete
  `.fluid/federation/<workspace>.digest-cache.json`, which has no expiry.
