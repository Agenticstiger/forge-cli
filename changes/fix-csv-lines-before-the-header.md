### Fixed

- **Each of several CSV files is read with its own lines before the header.** Where the first file has such
  lines, for example the name of a report, and a later one has none, DuckDB 2.0 leaves as many lines
  out of the later one: its header and its first rows. From FLUID 0.8 on every row lands, or the stream
  stops where the later file writes its dates otherwise. Before 0.8 the load is as it was, and a
  warning (`duckdb.csv.lines_left_out`) names the files and the number of lines. Both messages say what
  helps. Files of which no row is lost are read as before.
