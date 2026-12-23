### Fixed

- **The digests of a plan cover its text as written.** `planDigest` is taken over text in Unicode
  NFC. A plan with text in another form now also records `textDigest`, the digest of its text as
  written. `fluid apply`, `fluid runs verify-release` and `fluid ship` check both. A plan whose text
  is all in NFC has no new field and keeps its digest.
- **A document with two keys that are the same key in canonical JSON has no digest.** `fluid plan`
  refuses such a contract. `fluid contract digest` prints none for one with a number beside the same
  number in quotes. The message names the place.

### Upgrade notes

- A plan or a sealed release that an older fluid made, and that holds text not in Unicode NFC, is
  refused (`apply_plan_digest_plan_text_unbound`; `not-intact` for a release). The message names
  the first place. Run `fluid plan` again, or seal the release again, and approve the new digest.
  Use this version on the machine that applies too: an older one does not read `textDigest`.
- A contract with two such keys (a number beside the same number in quotes, or two spellings of one
  text) is refused by `fluid plan`. Rename or remove one of them.
