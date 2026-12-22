### Changed

- **`fluid profile` measures a request's statistics across related tables where a large
  Parquet read is held, in DuckDB.** Rank correlations (`kendallTau/1`, `spearmanRho/1`), the
  groupings a request asks for (`cliqueColumns`, a relationship's `groupBy` and `linked`),
  each relationship's children per parent, and a fidelity block's grouped histograms,
  quantiles and `mean/1` grid sums are counted with aggregate queries instead of reading every
  value into Python. The profile is byte for byte the one a read in Python writes: a value, a
  key or a sum that DuckDB does not read exactly as the statistics registry does, or that
  could leave 128-bit integers, is measured in Python as before, and a record the contract
  refuses is refused with the same message.
