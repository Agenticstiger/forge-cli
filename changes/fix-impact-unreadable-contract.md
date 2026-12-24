### Fixed

- **One contract with an impossible date no longer stops a command that reads the workspace.** A
  value such as `2025-02-30` in any contract ended `fluid diff --impact` with "day is out of range
  for month". Such a contract is left out, as one with a YAML error is.
- **`fluid diff --impact` names the contracts it could not read.** One of them may read the
  product, so "no contract in the workspace reads it" says so now.
