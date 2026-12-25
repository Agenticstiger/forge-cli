### Changed

- **`fluid verify` shows what a PII scan found.** For an acquisition build that names `dlp_scan` or
  `tokenize_pii` in `preLand`, it lists the landed columns that look like PII, the streams that could
  not be scanned, and whether the last run scanned at all. These are notes: the scan reads a sample
  and goes by patterns, so they change no exit code and no report.
- `emit_lineage_input` in `preLand` does nothing, and a build that names it now gets a warning.

### Fixed

- **The texts on `tokenize_pii` say that it scans.** Its description told that the hook replaces
  values. In a build it names the columns that look like PII, and the rows land as they are. To land
  a column masked, declare `policy.privacy.masking`.
- **`tokenize_pii` scans without `dlp_scan` beside it.** It recognises no column by itself, so it brings
  the scan of `dlp_scan` with it now.
- The PII scan no longer names a date as a phone number, nor a hash or a token as a card number.
- The refusal of a masked expose by an inline-SQL build advises to remove the masking rule only if
  the columns are not sensitive.

### Upgrade notes

- A build that names `tokenize_pii` in `preLand` has always landed the values as they are. If you
  relied on it to replace them, look at what the build landed, and declare `policy.privacy.masking`
  for those columns. Up to 0.55.0 a build that names only `tokenize_pii` named no column either, so look
  once at what such a build landed.
