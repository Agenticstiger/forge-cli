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
  none, so it stays when its value is a flag, a number, a date or a plain label: up to 64
  characters of words of letters and digits joined by `-`, `_`, `.`, `/` or a space (`oauth`,
  `HS256`, `rotate-90d`, `AWS Secrets Manager`). A word of letters ends in at most three digits
  (`oauth2`, `x509`) and a word may open with digits (`90d`, `2fa`), but no word holds digits
  inside its letters (`s3cr3t`), and three words of digits in a row (`1234-5678-9012-3456`) are
  no label; the standard names that hold digits inside (`k8s`, `argon2id`, `A256GCM`,
  `secp256k1`) are listed. A number written as text (`-1`, `0.95`, `95%`), a duration (`PT26H`,
  `1h30m`) and a date or a moment (`2026-12-31`, `2026-12-31T23:59:59Z`) stay too. A random
  token, a run of hex, an encoded credential, a password with a symbol in it (`Hunter2!Summer`),
  a URL, a placeholder or a sentence under such a key is left out, as is a block or a list. A
  label and value pair and a URL parameter of such a name are held to the same rule in every
  export, and the Linux Foundation ODPS export reads a command-line flag and a query written as
  text the same way: `--auth-type oauth` stays, `--secret-source s3cr3tP4ss` goes with its
  value. A secret of letters alone, or of one word and up to three digits (`hunter2`), cannot be
  told from a label by its shape and stays. The rules for values still apply to what it holds, a
  signed link is still told by its signature parameter, and every key that names a secret
  (`password`, `token`, `token_value`, `password_hash`, `api_key`) is left out as before.
- **A key that names a secret is recognised however it is spelled.** The rules that read a key
  by its words, the rules for a connection block and a location, and the Linux Foundation ODPS
  sanitiser now read a key in a plain form: full-width letters and other compatibility forms are
  their plain letters, an accent is its letter, and an invisible character (a zero width space,
  a soft hyphen) or a combining mark inside a word is not there. The sanitiser also decodes a
  percent-escape in a key (`%70assword`), as the other rules did. The key itself is never
  changed, so an ordinary key that is not ASCII (`café_total`, a Japanese column name) is
  written as it was, and a key in plain ASCII reads as before.
