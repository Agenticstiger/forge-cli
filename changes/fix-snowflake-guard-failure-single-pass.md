### Fixed

- **A long plan output no longer stalls the explanation of a failed Snowflake plan.**
  The checks that turn a failed `tofu plan` into one clear refusal (the column guard, the region
  check and the role check) count the errors that `tofu` printed as text with a pattern whose
  leading blanks and frame characters could run over line ends. On a long stretch of blank or
  frame-only lines it read the rest of the stretch again from each line, so the time grew with
  the square of the number of lines: 1.5 seconds for 32,000 blank lines, and 18 seconds when
  each line held a frame character and three blanks. It now reads the output once. The errors
  it finds, and the refusals built from them, are the same as before.
