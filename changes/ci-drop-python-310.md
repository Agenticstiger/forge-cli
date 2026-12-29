### Removed

- **Python 3.10 is no longer supported.** The package requires Python 3.11 or later.

### Changed

- **Files that `fluid` generates use Python 3.12.** This covers Dockerfiles, CI
  pipeline files and the default Python version of the local provider. A scaffolded
  provider plugin declares `requires-python = ">=3.11"`, and the local provider rejects a
  Python version below 3.11.

### Upgrade notes

- `fluid` needs Python 3.11 or later from this release. An environment on Python 3.10
  stays on 0.55: pip selects it by itself.
- Python 3.10 has had no security fixes since October 2026.
