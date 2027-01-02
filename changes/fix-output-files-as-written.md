### Fixed

- **An append to a CSV or JSON output writes the earlier rows again as they are.** In a CSV output whose
  first text in quotes comes after 20,480 rows, such a text got more quotes with each run, and one with
  a comma stopped the load. A CSV output of one column with a semicolon in its texts was read as one of
  two columns. In a JSON output the earlier rows were read back by the declared types: in a contract
  before FLUID 0.8 an earlier `3.7` of a column declared as whole numbers became `4`, `8` became `8.0`,
  and a date lost its time.
- **Splitting late rows off (`allowedLateness`) changes no value.** A CSV or JSON output was read with
  guessed types and written again: the text `10.50` became `10.5`, and `TRUE` became `true`.
