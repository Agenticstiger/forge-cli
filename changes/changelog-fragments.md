### Changed

- **A pull request records its change as a file under `changes/`, not as lines in
  `CHANGELOG.md`.** Each pull request adds one changelog fragment, and the release pull
  request folds every fragment into the release's section with
  `python scripts/changelog_fragments.py fold <version>`. Pull requests waiting in the merge
  queue no longer conflict over `CHANGELOG.md`. The new `Changelog` check fails a pull request
  that changes `fluid_build/` without a fragment, unless it carries the `skip-changelog` label,
  and refuses new lines under `## [Unreleased]`. `CHANGELOG.md` stays the release record, in the
  same form as before.
