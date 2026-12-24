### Fixed

- **A host named in `NO_PROXY` is reached without the proxy.** The requests of `fluid` to
  schema registries, catalogs, Airbyte, Kafka Connect, OpenBao and Vault, and Flink chose the
  proxy by the host's address, so only an address in `NO_PROXY` had an effect. Name and address
  both count now.
- **A request for a loopback address never goes to a proxy**, whatever `NO_PROXY` says.
- **An https service at a public address is reached through a proxy.** Its certificate was checked
  against the address and never fitted. It is checked against the name now, and the proxy looks
  the name up. An https service at a private address still needs its host in `NO_PROXY`.
- **A proxy that is itself reached by https is checked against its own name**, no longer against
  the name of the service.
