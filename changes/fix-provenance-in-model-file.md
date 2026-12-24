### Fixed

- **A forged contract no longer carries a record that `fluid validate` refuses as a tag on
  Snowflake and Databricks.** `labels.provenance` and `labels.agenticStageManifest` held a whole
  JSON record, and a tag there takes at most 256 characters. They now say it in a few words, such
  as `12 claims, 3 of low confidence`, and the labels about repairs and fallbacks end where a tag
  does. The full record is in the model file beside the contract, under
  `source_summary.forge_record`. The MCP tool `read_logical_model` leaves it out.
- Repair details are masked like other stored records.

### Upgrade notes

- `labels.provenance` and `labels.agenticStageManifest` are no longer JSON. Read
  `source_summary.forge_record` in the file `labels.modelSidecar` names: `provenance`, `stages`,
  `fallbacks` and `repairs`.
