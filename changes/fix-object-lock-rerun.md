### Fixed

- **A re-run of a release publish under `--release-to-require object-lock:N` passes for the objects
  the first run wrote.** An object that is already in the bucket meets the minimum when its
  retain-until date is at least its own write time (`LastModified`) plus N days, less the 60
  seconds of slack an object written in the run has. That is the lock the bucket default gave it
  when it was written. This holds for an object a CI retry finds after a partial failure and for a
  release that another run already published, so a bucket default of exactly N days is enough for
  a pipeline that retries. An object whose lock ends before that point, such as one whose
  retention was shortened soon after the write, is refused with the count and the earliest end
  (the message says the days count from the write), and an object whose lock has run out is
  refused.

### Upgrade notes

- `object-lock:N` on `--release-to-require` asks that each object of the release was locked for at
  least N days from its write. An object written 29 days ago under a 30-day default passes
  `object-lock:30` on a re-run with one day of lock left, and an object written more than N days
  ago passes with any lock that has not run out. To gate a release for N more days from now,
  extend each object version's retention with `aws s3api put-object-retention`.
  `fluid runs receipt check --require-locked-days N` keeps counting N days from the time of the
  check.
