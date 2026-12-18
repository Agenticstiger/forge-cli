# Changelog fragments

A pull request that changes what users see adds one file here, a changelog fragment.
The release pull request folds every fragment into `CHANGELOG.md` and deletes it, so
pull requests never edit the same lines of `CHANGELOG.md` and never conflict over it.

Name the file after your branch, with `-` for `/`: `changes/fix-report-paths.md` for the
branch `fix/report-paths`. A name holds letters, digits, `.`, `_` and `-`, starts with a
letter or a digit, and ends in `.md`. Write it as the lines will read in
`CHANGELOG.md`: one or more of these headings, each followed by its bullets.

- `### Added`
- `### Changed`
- `### Deprecated`
- `### Removed`
- `### Fixed`
- `### Security`
- `### Upgrade notes`
- `### Known issues`

For example:

```markdown
### Fixed

- **`fluid validate --report` writes the report where it is named.** A report path
  that is a symbolic link is replaced, not followed.

### Upgrade notes

- A report at a name that is a symbolic link is now replaced: point `--report` at the
  file you want written.
```

Bullets sit one under another, and the release keeps them that way. A line of a bullet
that starts with `#`, such as a comment in a code block, is indented with the bullet, so
it never reads as a heading.

The `Changelog` check fails a pull request that changes `fluid_build/` and adds or
updates no fragment. Label the pull request `skip-changelog` when nothing a user sees
changes, such as a refactor or a comment. No pull request adds lines under
`## [Unreleased]` in `CHANGELOG.md`: the check refuses them.

To see what the next release will say, without changing anything:

```bash
python scripts/changelog_fragments.py fold 1.2.3 --draft
```

The release pull request runs the same command without `--draft`. It moves what
`## [Unreleased]` holds and every fragment, oldest first, into `## [1.2.3] - <date>`.
