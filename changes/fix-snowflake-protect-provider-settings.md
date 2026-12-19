### Changed

- **A project `.env` no longer sets the Snowflake settings that choose where sign-in
  settings and tokens are read from or written to, how the server's certificate is
  checked, or where traffic and a browser sign-in go.** Set them in the shell or in
  your own secrets file.

### Fixed

- **A Snowflake account written as a locator with a region and a cloud
  (`xy12345.eu-central-2.aws`) keeps its cloud suffix, so the provider reaches the
  right host, and a private-link host form keeps its private-link label.** Before, the suffix was dropped and the sign-in failed on the
  certificate.

### Upgrade notes

- These names are no longer read from a project `.env`: `SNOWFLAKE_CONFIG_PATH`,
  `SNOWFLAKE_PROFILE`, `SNOWFLAKE_USE_LEGACY_TOML_FILE`,
  `SNOWFLAKE_SKIP_TOML_FILE_PERMISSION_VERIFICATION`, `SNOWFLAKE_HOME`,
  `SNOWFLAKE_CONNECTIONS`, `SNOWFLAKE_DEFAULT_CONNECTION_NAME`,
  `SNOWFLAKE_CONNECTION_NAME`, `SNOWFLAKE_DISABLE_OCSP_CHECKS`,
  `SNOWFLAKE_INSECURE_MODE`, `SNOWFLAKE_CERT_REVOCATION_CHECK_MODE`,
  `SNOWFLAKE_MIN_TLS_VERSION`, `SNOWFLAKE_DISABLE_SAML_URL_CHECK`,
  `SNOWFLAKE_NO_PROXY`, `SNOWFLAKE_TMP_DIRECTORY_PATH`,
  `SNOWFLAKE_OAUTH_AUTHORIZATION_URL`, `SNOWFLAKE_OAUTH_REDIRECT_URI`,
  `SNOWFLAKE_OKTA_URL`, `SNOWFLAKE_TOKEN_ACCESSOR_TOKEN_ENDPOINT`,
  `SNOWFLAKE_TOKEN_ACCESSOR_REDIRECT_URI`, `SNOWFLAKE_TOKEN_ACCESSOR_MIN_TLS_VERSION`,
  `SNOWFLAKE_TOKEN_FILE_PATH`, `SNOWFLAKE_WIF_ALLOWED_HOST_SUFFIXES`,
  `SNOWFLAKE_TLS_CIPHERS`, `SNOWFLAKE_ENABLE_AWS_WIF_OUTBOUND_TOKEN`,
  `SNOWFLAKE_RUNNING_INSIDE_XP`, `SNOWFLAKE_RUNNING_INSIDE_SPCS`,
  `SF_TEST_BROWSER_OPENER`, `SF_SKIP_WARNING_FOR_READ_PERMISSIONS_ON_CONFIG_FILE`,
  `SNOWFLAKE_TROUBLESHOOTING_REPORT_PATH`, `SNOWFLAKE_TROUBLESHOOTING_ENABLED`, and every name starting with
  `SNOWFLAKE_OCSP_`, `SF_OCSP_`, `SNOWFLAKE_CRL_`, `SNOWFLAKE_PROXY_` or
  `SF_TEMPORARY_CREDENTIAL_`. Move the ones you use to your shell or to the file
  `FLUID_SECRETS_FILE` names.
- The path of the sign-in token file is read from the process environment only
  (`SNOWFLAKE_TOKEN_FILE_PATH`): an entry for `token_file_path` in a secret store
  (`FLUID_CREDENTIAL_STORE`) is no longer read. Set it in your shell or in the file
  `FLUID_SECRETS_FILE` names.
