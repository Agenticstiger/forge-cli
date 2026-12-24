### Fixed

- **A domain, upstream tables or several freshness targets in a catalog no longer stop
  `fluid forge data-model from-source`.** They were written into `metadata`, where the contract
  schema refuses them, so nothing was written at all. The domain is the contract's `domain`; the
  upstream tables and the freshness targets are labels (`catalogLineageUpstream`,
  `freshnessSlaSet`).
- **A label that lists names from a catalog is at most 256 characters**, what a tag holds on
  Snowflake and Databricks, where `fluid validate` refuses a longer one. It ends in "and N more";
  the model file beside the contract has the whole list under `source_summary`.
