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
  state, and FLUID to ODCS to FLUID stays lossless at both versions, the lineage of a
  nested column included. A value in any other shape stays where it was, and a value
  that holds a credential (a webhook URL as the channel, a `{{ secret.* }}` reader) is
  written into no native field, as it is not written into `fluidExtras`.
- **The ODPS v4.1 (Linux Foundation) export states one freshness objective, the declared
  one.** `SLA.freshness.maxAgeHours` and the `updateFrequency` dimension come from
  `qos.freshnessSLO` (`PT26H` is 26 hours); only when none is declared do they come from
  the longest wait between two runs of the schedule of the build that writes the port,
  which is now read where FLUID writes it (`trigger.schedule`), and only for a schedule
  that states one wait (a daily or weekly one). No `measurementWindow` is written, an
  objective the export cannot read is kept as written rather than replaced by a guess,
  and only an ISO 8601 duration is labelled as one. A `metadata.sla` that replaces the
  freshness block is the objective the `updateFrequency` dimension states.
- **The ODPS v4.1 export header states the contract's own values.** `productVersion` is
  the contract's version, or the one version all its exposes state (`1.0.0`, not the `1`
  an id suffix gives), and is left out when neither names one. `categories` is the
  contract's domain. `schema` is the URL the specification publishes its schema at,
  `https://opendataproducts.org/v4.1/schema/odps.json`. The `_legacy` block is gone, and
  with it the crash it caused on contracts whose columns are names: four shipped 0.7.1
  examples export now. `dataHolder` is written only for an owner that names its
  organisation; the owner team, which is not the legal entity that holds the data, is
  kept in `x-fluid.owner`, and `consumes` in `x-fluid.consumes`.

### Security

- **ODCS and ODPS v4.1 exports no longer carry a build's connection.** The FLUID blocks
  an ODCS contract carries in its `fluidExtras` custom property, and an ODPS v4.1
  document in `x-fluid` (`fluid generate artifacts`, `fluid generate standard`, the
  per-port contracts of `--emit odps-bitol` and every publish that sends either), now
  keep only what a published document may: each build keeps its `id`, `description`,
  `pattern`, `engine`, `outputs`, `dependencies`, the `kind`, `mode` and `streams` of its
  source and the `type`, `schedule` and `timezone` of its trigger. Its connection, SQL,
  credentials and runtime settings stay in the bundle. Any other block carried verbatim
  (a binding, governance) loses a key that names a secret, where one lives or a
  connection, and a string that holds a `{{ secret.* }}` placeholder, a `{{ env.* }}`
  placeholder of a credential-shaped variable, URL userinfo or a credential. The export
  warns how many values it left out, never which. A signed link (a signature, token or key
  in its query or fragment) is left out like any other credential, and a key spelled with
  full-width letters is read as the plain one. A contract's `schemaSignature` digest
  and the `secretEnv` and `secretKeyring` names a masking policy reads its key from (the
  schema allows only `FLUID_DISTORTION_*` variables and `distortion.*` entries there) stay.

- **ODCS servers and object names no longer copy a credential from a binding.** What
  `servers[]` takes from `binding.location` (the endpoint, host, path, bucket, catalog
  URI, warehouse and the rest) and the schema object's `physicalName` are held to the same
  rule as every other value an export carries: a URL loses its `user:password@`, and a
  value that holds a `{{ secret.* }}` or credential-named `{{ env.* }}` placeholder,
  userinfo a URL parser reads in any shape (extra slashes or a backslash after the scheme,
  one slash or none after `https:`, or `//user:password@host` with no scheme), a link whose
  token parameter has a percent-encoded name, or anything the shared redactor masks is not
  written (a required server field then takes its usual deploy-time placeholder). Nor is a
  host entry (a key that ends in `host`, `server` or `broker`, among others) that holds an
  `@`, an address or URL entry (`url`, `uri`, `endpoint`, `address`) with `user:password@` in
  front of its host, or any value of a binding's `location` that holds an `@` other than a
  leading one (`@stage/path`), whatever characters the password holds (white space, `/`,
  `?`, `#`); the copy of the binding in `fluidExtras` leaves the same values out. A URL is
  read wherever it sits in a value, under any key: after other words, after a leading space
  or line break, and with white space in its user or password. A file or table whose name
  holds an `@` is therefore left out of the published document, and the bundle keeps it. The
  ODPS v4.1 data access URL and the Bitol ODPS output ports already wrote none of these; a
  test now holds them to it.

- **A document imported with `fluid odcs import` or `fluid odps import` and published again
  keeps its own custom properties, roles, servers and other pass-through fields only where
  they hold no credential.** The exporters wrote what the import had no field for back
  verbatim, so a connection string, a password or a signed link in one of them reached every
  export and every catalog push. Each exporter now reads those fields by the rules of the
  rest of the export: an item of a list that holds a credential (a custom property, a role,
  a server, a quality check) is left out whole; so is a custom property (`{property,
  value}`, or `name`, `key`) whose name is a secret, as `dbPassword: ...` would be, while a
  column or a parameter that holds such a name and a value beside other keys loses only
  its value; the places of an imported server are read as a binding's `location` is; and
  what holds no credential is written as it was, in the same place and order. The same
  holds for an imported document's quality checks, its description object and the
  extensions an import keeps. A key whose name ends in a connection word
  (`oracleConnection`, `connectString`, `db_dsn`) is left out like `connection`.

### Upgrade notes

- `fluid odcs import` of a contract exported by this version restores each build in that
  reduced form, not whole. Keep the bundle or the source contract for the full builds.
- `fluid odcs import` now reads an ODCS document's own native fields into FLUID: a
  `classification` in FLUID's sensitivity vocabulary becomes the column's `sensitivity`,
  a single string example, foreign key or synonym becomes a column label, and a plain
  `{channel, tool: slack}` support entry becomes `metadata.owner.slack`. Only a document
  `fluid` wrote (it carries the `fluidExtras` property) has its one schema object's plain
  `{role, access: read|write}` entries of `roles` read back as the readers and writers of
  `policy.authz`; the `roles` of a third party's document stay inert, as before, so
  importing one grants nothing, and a `context.instructions` becomes an expose's
  `ai-instructions` only under the same rule. What FLUID wrote is named in the
  `nativeFromFluid` list of `fluidExtras`; a document that is only republished from a third
  party's import never lists them, whatever else it carries.
- A reader of the ODPS v4.1 export that used `product._legacy` reads `product.details`
  instead; the columns of each output port are in the ODCS contract written beside it.
  A reader of `SLA.freshness.maxAgeHours` now gets the declared objective.
