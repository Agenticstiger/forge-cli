### Added

- **A column restriction can select its columns by tag.** An entry of
  `exposes[].policy.authz.columnRestrictions` may write `tag: pii` instead of `columns`: it
  covers every column of the expose's schema whose `tags` hold `pii`, in schema order, with the
  same `principal`, `access` and `mask` as a written-out list. The selection is made when the
  contract is compiled, so Snowflake column masks, Databricks column masks, BigQuery policy
  tags and Lake Formation excluded columns protect exactly those columns, and `fluid verify`
  checks the same ones. A column tagged later is covered at the next `fluid apply`. On
  Snowflake each selected column gets its own masking policy; the policy is not attached to
  the Snowflake tag, which every expose of the product shares, so a tag selector covers this
  expose's columns and nothing else (schema field in `fluid-schema-0.7.7.json`).

### Changed

- **A column restriction whose columns cannot be told is refused by every reader.** An entry
  that sets both `columns` and `tag`, or neither, a tag that is not a column tag word, a tag no
  column of the expose carries, a tag that only a nested field carries (a restriction covers
  whole top-level columns), and, while a tag selects, a column whose `tags` are not a list of
  tag words, are refused on Snowflake, Databricks, BigQuery and AWS: `fluid validate` refuses
  both and neither by the schema, and `fluid validate`, `fluid plan` and `fluid apply` refuse
  every one by name, with what to change. The MCP output
  port does not serve such an expose, the profiler does not release its table whole, the
  profile checks report it at `profile.source`, the schema policy engine reports an error, and
  `fluid verify` fails its Snowflake masking check. Before, the MCP output port, the profiler
  and the profile checks skipped an entry they could not read, which left its columns in.

### Upgrade notes

- **`tag` is a new field of `columnRestrictions[]` in `fluid-schema-0.7.7.json`.** A contract
  that uses it needs this forge release or later: an earlier one refuses the unknown key. Each
  entry of a 0.7.7 contract now names `columns` or `tag`, exactly one of them. An entry with
  neither restricted nothing on any platform, and `fluid apply` already refused it; the schema
  check now refuses it too. To select by tag, add the word to the `tags` of each column to
  restrict, then replace the restriction's `columns` with `tag: <word>`.
