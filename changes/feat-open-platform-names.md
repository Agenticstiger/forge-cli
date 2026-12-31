### Added

- **A contract of the FLUID 0.8.0 preview that writes a name Forge does not know
  stops every command that acts on it.** This holds for platforms, formats, engines,
  orchestrators, languages and catalogs. FLUID 0.8.0 takes any name, exactly as it is written,
  so Forge falls back to no default for it: `GCP` is not `gcp`, and `kafka` is not
  `kafka_topic`. The message names the place, the names Forge knows there and the likely one.
  A place that names nothing keeps its default. `fluid validate --spec-only`, the standard
  exports and `fluid docs` go on.
- **A contract of that preview also stops where Forge would write something it does not
  say.** A file on this machine in a format its writer does not write (`orc`, or `json` after
  inline SQL), and a dead letter format other than `ndjson` or `json`.
- **A build of that preview that names nothing to run is valid.** It may describe what another
  tool runs, so `fluid validate` only says it in a note, as `plan` and `generate schedule` do.
  `plan` goes on, and `apply` sets up the platform. On this machine an output that no build
  writes stops a plain `fluid apply`, as before. Forge runs nothing for such a build, and
  never an `ingest.py` the contract does not name. Asked to build, with `fluid apply --mode
  amend-and-build` or `fluid ship`, Forge ends with exit 1 when it ran nothing for such a
  build, unless the build is one that another tool runs, such as a dbt, Dataform or Glue build
  on its platform.
- **What a FLUID 0.8.0 contract says in `extensions` stays out of exports, catalog entries, the
  page of `fluid plan --html` and the copy of the contract beside a Glue or Snowflake table.** A
  warning names what was left out. `plan.json`, the bundle and what `fluid publish` sends to
  the Command Center hold the contract as written. The MCP gateway leaves it out of what it
  hands a model too, and says at start what it left out.

### Upgrade notes

- A contract of FLUID 0.7 behaves as before. When you change one to the 0.8.0 preview, write
  each name as the message gives it. A platform or an engine that Forge does not know is run
  by the tool that knows it.
