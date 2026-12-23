### Fixed

- **The `describe` tool and the `contract.yaml` and `expose.json` resources of the output-port MCP
  server show a model the same view.**
  - A `binding`, at any depth (`exposes[].binding` and `environments.*.exposes[].binding`), reads
    `platform`, `format` and `tableReference`; its location (a host, a path, options) and any
    other field stay out. `tableReference` is the table's name; for BigQuery and Snowflake it holds
    the project or database and the schema too. It is `null` for a file binding that names a path
    and no table, and `<unknown>` for a binding that names neither.
  - A mapping, a list, a non-empty string, a number or any other value under a key whose last word
    is a credential noun (`password`, `token`, `accessToken`, `client_secret`, `x-api-key`,
    `passphrase` and the like, in the singular or the plural, with any separator, in small letters
    or capitals and at any depth), or under `connection`, `connectionString`, `connectionUrl`,
    `jdbcUrl` or `dsn`, reads `<omitted>`. That includes the `credentials` and `secrets` blocks, so
    a block that only points to where a secret is kept reads `<omitted>` too. A key that names a
    thing (`token_type`, `secret_name`, `credential_store`, `maxTokensPerDay`), an amount of tokens
    (`maxTokens: 4096`), and a flag, `null` or an empty string keep their value.
  - A string anywhere in `contract`, `semantics`, `agentPolicy` and `title` that holds a registered
    secret, a `key=value` secret, a password in a URL or a token-shaped value is masked, and so is a
    string under any other credential-named key (`jwt`, `authorization`, `*Hash`).
  - `describe` returns `title`, `contract`, `semantics` and `agentPolicy` in that view, so a client
    may now get the string `<omitted>` where `describe` returned a mapping or a list. `exposeId`,
    `kind` and `version` are returned as they are.
  - The policy that the resources already left out stays out, and the rest of the documents is
    served as it was.

### Upgrade notes

- A client that read `binding.location`, `connection` or a `credentials` block from these
  resources must read the contract file, which the server does not serve: the `contract-path`
  resource returns its own URI, not a path. The server still binds to the full location to run
  queries.
