### Changed

- **A generated pipeline takes newer tools.** OSV-Scanner 2.8.1 and version 3.1.0 of Google's sign-in
  action are pinned to their commits, and the images `python:3.12` and `python:3.12-slim` to their state
  of 2 January 2027. Run `fluid generate ci` again to get them. The container in which Forge installs dbt
  where dbt is not on the machine takes the same image.
