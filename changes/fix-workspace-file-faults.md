### Fixed

- **A malformed `fluid.workspace.yaml` no longer stops a command.** `fluid validate` with no
  argument crashed when the file held a list, or an `owner` that is a list. A file, a `workspace`
  or an `owner` that is not a mapping is no setting now, and a warning names a file that is a list
  or a plain text. A `products_dir` that is no folder is a warning too.
- **A `ref_root` beside the `workspace:` mapping is read.** `fluid init` writes the mapping, and a
  top-level `ref_root` or `refRoot` next to it was ignored without a word. When both places set
  it, to different values, the one in the mapping is used and a warning says so.
- **The warning about an ignored `ref_root` is logged once per value and reason.** It was logged
  once per workspace file, so a service that loads each contract from a new directory logged it
  for every one and kept every path. The record of these warnings, and of those about
  `FLUID_REF_ROOT`, now holds 32 values. The error for a `$ref` outside the root says why each time.

### Upgrade notes

- A `ref_root` that sits beside the `workspace:` mapping takes effect now: contracts under that
  directory may compose fragments from the tree it names, inside the directory of the file. Remove
  the line if that is not wanted.
