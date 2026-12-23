### Changed

- **A project's dotenv file sets fewer of the settings that steer OpenTofu, its providers and the
  cloud CLIs.** Ignored and named are endpoints, sign-in, trust, logging, state encryption and
  program settings in the other spellings these tools read, such as `AWS_S3_ENDPOINT` beside
  `AWS_ENDPOINT_URL_S3` and `AWS_SHARED_CONFIG_FILE` beside `AWS_CONFIG_FILE`, as well as
  `KAFKA_CLIENT_KEY`, `GOOGLE_OAUTH_ACCESS_TOKEN`, `TF_LOG` and most of gcloud's `CLOUDSDK_*`. A
  project's file still brings its other credentials and names regions, projects, accounts, profiles,
  roles and warehouses.
- **Settings that name a library, a program or a configuration file for one, and a few that steer a
  host name, a proxy or a trace, are not taken from a project's dotenv file.** Ignored and named are
  those of OpenSSL (`OPENSSL_*`), Kerberos and
  GSSAPI, ODBC, SASL, the MySQL, MariaDB and Oracle clients (`ORACLE_HOME`), ssh and the shell, .NET,
  Git Credential Manager, the system keyring, GLib, Arrow, log4j, JAX and the C library's resolver,
  and `SODA_EXECUTABLE`. `KRB5CCNAME`, `KRB5_KTNAME`, `SASL_USERNAME` and `SASL_PASSWORD`, which name
  credentials, load as before.
- **A setting forge does not know stays out of OpenTofu when a project's dotenv file makes it.** The
  warning names it. The same variable from the shell or CI passes.
- **A Google credential from a project's dotenv file must sign in at Google's own services** over
  https, and name no other `universe_domain`, no program and no certificate setting. Key files,
  `gcloud` logins and the files that `google-github-actions/auth` writes pass.
- **A credential's path in a project's dotenv file is read from the folder `fluid` runs in**, for
  OpenTofu, dbt and the cloud CLIs alike.
- **An endpoint in a project's dotenv file does not load beside a credential file that is yours.**
  For Google, gcloud, Azure and Snowflake that is a path out of the project, and for Google also a
  document that takes its token from a file, an address or the machine. The credential itself still
  loads, and so does the name of a Snowflake account.
- **dlt takes only `warehouse`, `role`, `private_key` and `private_key_passphrase` as options in a
  project's own Snowflake connection string or `QUERY`.** Another option fails the build and is
  named. A key file goes in `SNOWFLAKE_PRIVATE_KEY_PATH`, with an account and not a host.

### Upgrade notes

- If a project's `.env` holds a setting that is ignored now, `fluid apply`, `fluid verify` and
  `fluid publish` name it and go on without it: export it in the shell or CI instead. Look for
  `GOOGLE_OAUTH_ACCESS_TOKEN` and `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT` first. Without them a run
  signs in with whatever other Google login it finds, which may be your own. `TF_LOG` and
  `PYTHONWARNINGS` are ignored too, and so are
  `OPENSSL_CONF`, `KRB5_CONFIG`, `ODBCINI`, `ODBCSYSINI` and `ORACLE_HOME`, which some projects set
  to reach an older server or to find a driver, `PYTHON_KEYRING_BACKEND`, often set in a container
  without a keyring, `LIBMYSQL_ENABLE_CLEARTEXT_PLUGIN`, which some MySQL sign-ins need, and
  `SODA_EXECUTABLE`.
- A dlt build stops when a project's own Snowflake connection string or `QUERY` holds an option other
  than `warehouse`, `role`, `private_key` or `private_key_passphrase`. The error names it. Export
  that option in the shell or CI, together with the credentials it goes with.
