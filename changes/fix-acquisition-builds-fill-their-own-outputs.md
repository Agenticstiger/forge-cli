### Fixed

- **Two DuckDB acquisition builds without an `id` no longer run as one.** The second took the expose
  and the quality gates of the first and wrote over its rows. Its own expose stayed empty, and
  `fluid apply` reported two builds executed. Both are refused now, before anything is read: give
  each build an id of its own.
- **A DuckDB acquisition build no longer writes over the output of an SQL build.** With an SQL build
  on DuckDB before it in the contract, and no `id` on either, it wrote its rows into the SQL build's
  output, and its own stayed empty, with exit 0. Each fills its own now, in either order.
- **An acquisition build with neither an `id` nor `outputs` never takes the output of another
  build.** Beside another build, in a contract with several exposes, a DuckDB, dlt, Meltano or
  Airbyte build wrote into the first expose or into the one another build names. It is refused now.
  The only build of a contract still writes to the first expose.
- **A DuckDB acquisition build with more outputs than streams is refused.** It writes one output per
  stream, so the rest stayed empty with exit 0. The message names the outputs. Two exposes with the
  same path or the same table count as one, and an output on `pgvector`, `kafka` or `confluent`, which another stage
  delivers, is a warning.
- **A DuckDB acquisition build without an `id` is held to its own quality gates.** When it was not
  the first build of the contract, the gates of the first one were used, often none.

### Upgrade notes

- If a contract has two DuckDB acquisition builds without an `id`, the first one's output holds the
  rows of the second, and the second one's output is empty or old. Give each build an id and run
  both again.
- If a contract has an SQL build on DuckDB before a DuckDB acquisition build, both without an `id`,
  the output of the SQL build holds the rows of the other. Run `fluid apply` again with the builds.
- If an acquisition build has neither an `id` nor `outputs`, and the contract has other builds and
  several exposes, name its `outputs`. Look at the output of the other build too: it can hold rows
  of the acquisition build.
- If a DuckDB acquisition build names more outputs than it reads streams, `fluid apply` stops now
  and names them, except for two names of one place and for an output on `pgvector`, `kafka` or
  `confluent`. As a rule nothing was ever written to the later ones: give each a build of its own.
  Take the file of the late rows, `<output>__late_events`, out of `outputs`: a late arrival policy
  writes it beside a local output without being asked.
- If a DuckDB acquisition build without an `id` has quality gates and is not the first build of its
  contract, those gates apply for the first time. A run can now fail on rows that passed before.
