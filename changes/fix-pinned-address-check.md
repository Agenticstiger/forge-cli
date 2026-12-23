### Security

- **The connection checks for orchestrators and Iceberg catalogs read the address they are
  given.** Before a request that carries a credential, forge-cli checks the IP address the
  connection is pinned to. For a host the operator neither chose nor listed, a value that is
  not an IP address is now refused, and the value is never looked up as a name. A metadata
  address inside the local-use NAT64 range (`64:ff9b:1::/48`) is recognised and refused.

### Fixed

- **A host name that cannot be looked up is refused with a message.** A
  `deployment.server_url` or a catalog URL such as `http://a..b/` ended in a `UnicodeError`.
