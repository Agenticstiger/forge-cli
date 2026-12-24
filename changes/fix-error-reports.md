### Fixed

- **`fluid validate --quiet` prints one line for a run that stops.** A contract or a bundle that
  cannot be loaded gave a heading and a line for each detail, and a long line was broken at 80
  columns. It is one line on stderr now, with what failed.
- **`fluid contract-validation` prints no traceback.** A run that failed printed the error, and
  then the whole Python traceback. The traceback comes with `--debug` only.
