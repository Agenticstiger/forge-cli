### Fixed

- **A control character in a contract or a bundle is spelled out in an error message,** `\x1b` for
  example, and no longer reaches the terminal: in the errors that `fluid` prints with a code or with
  a fix, and in those of `fluid bundle` and `fluid split`. So is one in a digest that a manifest
  records, where `fluid validate` and `fluid validate-artifacts` print it.
- **`fluid test --output junit` writes a file that a CI server can read** when a contract, an error
  or Soda's output holds a character that XML does not allow. It is spelled out too.
