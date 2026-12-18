### Security

- **ODCS exports no longer carry a build's connection.** The FLUID blocks an ODCS
  contract carries in its `fluidExtras` custom property (`fluid generate artifacts`,
  `fluid generate standard`, the per-port contracts of `--emit odps-bitol` and every
  publish that sends ODCS) now keep only what a published document may: each build keeps
  its `id`, `description`, `pattern`, `engine`, `outputs`, `dependencies`, the `kind` and
  `streams` of its source and the `type`, `schedule` and `timezone` of its trigger. Its
  connection, SQL, credentials and runtime settings stay in the bundle. Any other block
  carried verbatim (a binding, governance) loses a key that names a secret, where one
  lives or a connection, and a string that holds a `{{ secret.* }}` placeholder, a
  `{{ env.* }}` placeholder of a credential-shaped variable, URL userinfo or a
  credential.

### Upgrade notes

- `fluid odcs import` of a contract exported by this version restores each build in that
  reduced form, not whole. Keep the bundle or the source contract for the full builds.
