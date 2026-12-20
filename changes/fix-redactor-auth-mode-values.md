### Fixed

- **A contract's authentication mode is no longer registered as a secret.** `policy.authn`
  holds a mode from a fixed list (`custom`, `none`, `iam`, `jwt`, and so on). The key name
  contains `auth`, so its value was registered as a secret and masked wherever the same
  letters appear: the table comment that `fluid apply` writes on a Snowflake table read
  `***REDACTED***er` for `customer`, in the description and in the copy of the contract the
  comment keeps. The comment keeps its words now. The same holds for a key that ends in
  another mode or person word (`authenticator`, `auth_type`, `author`), and for a
  `{{ env.AUTH_MODE }}` or `{{ env.AUTHOR }}` variable in a build. A key that goes on after
  the word, such as `authn_data` or `authentication_header`, and a value under a credential
  key such as `password` or `auth_token`, are registered and masked as before. Printed JSON
  and log records still mask the value of a key such as `authn` where it stands.
