### Fixed

- **A key that names an authentication mode keeps a value out of the secret registry only when
  it is a known mode word.** A key whose last word is `authn`, `authz`, `authenticator` or
  `author`, or whose last two words are `auth`, `oauth`, `authentication` or `authorization`
  followed by `type`, `mode`, `method`, `scheme` or `flow`, holds a word such as `custom` or
  `externalbrowser` as a rule, and a registered value is masked wherever its letters appear
  (`custom` inside `customer`). The registry leaves out the value under such a key when it is
  a `policy.authn` value of the contract schema, an `authenticator` value of the Snowflake
  connector (`snowflake`, `externalbrowser`, `oauth`, `snowflake_jwt`, `username_password_mfa`,
  `programmatic_access_token`, `workload_identity`, `oauth_authorization_code`,
  `oauth_client_credentials`), or `basic`, `bearer`, `digest`, `none` or `pat`. Any other value
  under such a key is registered and masked in the table comment that `fluid apply` writes and
  in the generated module. The same holds for a `{{ env.AUTH_MODE }}` variable in a build,
  whose value is masked in the build's output. A key outside that list (`authority`,
  `authorizer`, `auth_provider`) is registered whatever it holds.
- **A flag, a null word, a short number or a short glob is never registered as a secret
  literal.** A registered literal is masked wherever it stands as a whole word, so a flag such
  as `true` that a variable named like a credential holds (`CI_PAT=true`) is no literal to
  register. The values `true`, `false`, `yes`, `no`, `on`, `off`, `null`, `none`, `nil` and
  `undefined`, a number shorter than 6 characters, and a value shorter than 6 characters that
  holds `*` or `?` (a glob such as `*.py`) are left out of the registry whatever name holds
  them: the environment read at the start of a command, a contract's credential keys and the
  variables of a build all follow it.
  The value is still masked where it stands after its name (`CI_PAT=true`). Any other value,
  a short word included, is registered as before.
