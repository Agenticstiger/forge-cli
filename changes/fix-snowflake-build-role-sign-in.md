### Fixed

- **The check of a Snowflake build's role no longer asks anyone to approve a sign-in.** Before
  the build phase of `fluid apply --mode amend-and-build` or `replace-and-build`, `--dry-run`
  included, forge checks whether the role each Snowflake build runs as reads what the masks and
  row filters hide. It signed in for that with every sign-in but a browser one, so a sign-in
  that asks for an MFA approval (`SNOWFLAKE_AUTHENTICATOR=username_password_mfa`, or a
  password, for which Snowflake can send an enrolled user an MFA push) asked again on every
  such apply. The check now opens a session only with a key pair, an OAuth token or workload
  identity, the sign-ins forge's Snowflake connection makes that ask no one for anything; any
  other setting signs in there with a password, whatever `SNOWFLAKE_AUTHENTICATOR` names. For
  those it prints a note that names the sign-in it did not start, and the apply goes on.
