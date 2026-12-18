### Fixed

- **`fluid generate artifacts` names the product in `MANIFEST.json`.** Its
  `contractId` was always `""`; it is now the id `fluid bundle` records, for a bundle
  and for a raw contract alike.
- **ODCS exports write what ODCS has a field for into that field.** A catalog that
  reads ODCS now sees, without reading FLUID's `fluidExtras` custom property:
  - a column's `sensitivity` as the property's `classification`;
  - its `labels.example` as `examples`, its `labels.references` as a `foreignKey`
    entry of `relationships` (where the reference has a shape the version written
    accepts: `table.column` at 3.1.0, more parts at 3.2.0) and, at 3.2.0, its
    `labels.synonyms` as `synonyms`;
  - a string column's one `regex` validation rule as `logicalTypeOptions.pattern`
    (its quality rule is written as before);
  - an expose's `policy.authz` readers and writers as `roles` (`access: read` or
    `write`; with several exposes in one document each entry's `description` names
    the expose);
  - `metadata.owner.slack` as a `support` entry with `tool: slack`;
  - at 3.2.0, an expose's `ai-instructions` semantics label as the schema object's
    `context.instructions`.

  `fluid odcs import` reads each back, so `fluidExtras` keeps only what ODCS cannot
  state, and FLUID to ODCS to FLUID stays lossless at both versions. A value in any
  other shape stays where it was.

### Security

- **ODCS exports no longer carry a build's connection.** The FLUID blocks an ODCS
  contract carries in its `fluidExtras` custom property (`fluid generate artifacts`,
  `fluid generate standard`, the per-port contracts of `--emit odps-bitol` and every
  publish that sends ODCS) now keep only what a published document may: each build keeps
  its `id`, `description`, `pattern`, `engine`, `outputs`, `dependencies`, the `kind` and
  `streams` of its source and the `type`, `schedule` and `timezone` of its trigger. Its
  connection, SQL, credentials and runtime settings stay in the bundle. Any other block
  carried verbatim (a binding, governance) loses a key that names a secret, where one
  lives or a connection, and a string that holds a `{{ secret.* }}` placeholder, a
  `{{ env.* }}` placeholder of a credential-shaped variable, URL userinfo or a
  credential.

### Upgrade notes

- `fluid odcs import` of a contract exported by this version restores each build in that
  reduced form, not whole. Keep the bundle or the source contract for the full builds.
- `fluid odcs import` now reads an ODCS document's own native fields into FLUID: a
  `classification` in FLUID's sensitivity vocabulary becomes the column's `sensitivity`,
  a single string example, foreign key or synonym becomes a column label, a plain
  `{channel, tool: slack}` support entry becomes `metadata.owner.slack`, and, in a
  document with one schema object, each `{role, access: read|write}` entry of `roles`
  becomes a reader or writer in the expose's `policy.authz`, which `fluid apply` grants.
  Review the readers and writers of an imported contract before applying it.
