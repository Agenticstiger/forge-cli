### Fixed

- **The Snowflake output port signs in with a passphrase-protected key.** `fluid mcp output-port
  serve` read `SNOWFLAKE_PRIVATE_KEY_PATH` and gave the connector the key file alone, so a key
  protected by a passphrase, the usual way to keep a key, could not sign in: the connector stopped
  with "Private key is encrypted but no passphrase was provided". The driver now also reads
  `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`, the variable the Snowflake provider, the dbt profile and
  the catalog already read, and gives it to the connector. The value is not logged, and the cached
  connection records only whether a passphrase is set. A key with no passphrase signs in as before,
  and so does a password.

### Upgrade notes

- With snowflake-connector-python 4.x, a `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` that is set next to a
  key file with no passphrase now stops the output port's sign-in ("Password was given but private
  key is not encrypted"), as it already does in the Snowflake provider. Unset the variable for
  that key. The connector 5.x accepts it.
