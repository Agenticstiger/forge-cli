### Fixed

- **In a contract of FLUID 0.8.0, a quality rule whose `selector` is an expression, or names a
  column the output does not have, is reported as not checked.** It no longer fails `fluid test`,
  and `fluid validate` says so.
