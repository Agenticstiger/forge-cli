### Fixed

- **An export keeps the connection id of an alert route.** `alerts.routes[].connection`
  names the scheduler connection that holds a route's address, URL or key, and the schema says
  a route carries no secret. The rule that keeps a connection out of a published document
  dropped the key whatever it held, so a webhook route that went through ODCS (`fluidExtras`),
  the Linux Foundation ODPS (`x-fluid`), Bitol's ODPS or the FLUID Spec a catalog holds came
  back without it, and an ODCS document imported again no longer validated ("connection is
  required for a webhook route"). The id stays when `connection` is the schema's own key of a
  route in the list under `alerts.routes` (at the root of the block, or under `customFields`),
  and its value is a plain id that does not read as a key (`hooks_conn`, `slackOpsProd`,
  `awsS3Eu1Prod`: a name in camelCase or PascalCase is words, however often its case
  switches). A block, a URL, a host with a port or a path, an address with a user, hex, a
  UUID, a random token, and a vendor key a `.`, `_` or `-` cuts into pieces (`SG.<...>.<...>`,
  `key-<hex>`, `npm_<...>`) are left out as before. A `connection` anywhere else (a build's
  source, a binding, another `alerts` block) goes as before.
- **An export keeps a key that only describes a secret.** A key was read as a secret when one of
  its words was `auth`, `pass`, `token`, `sig`, `cookie`, `sas`, `jwt` or a longer word of a
  secret, so `auth_type`, `pass_rate`, `token_count_source`, `auth_required`, `secrets_policy`
  and `signature_required` were left out of every export, of the command-line flags and
  label and value pairs the Linux Foundation ODPS export reads, and made a URL with such a query
  parameter read as signed. A key whose last word is a flag, a count, a kind, a policy or where
  something comes from (`required`, `optional`, `enabled`, `count`, `rate`, `total`, `limit`,
  `ttl`, `type`, `kind`, `mode`, `method`, `scheme`, `algorithm`, `format`, `provider`, `level`,
  `policy`, `source`, `strategy` and a few like them) says something about a secret and holds
  none, so it stays when its value is a flag, a number or a label; a block or a list under such
  a key is left out as before. The rules for values still apply to what it holds, a signed link is
  still told by its signature parameter, and every key that names a secret (`password`, `token`,
  `token_value`, `password_hash`, `api_key`) is left out as before.
