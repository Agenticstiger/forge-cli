### Fixed

- **An `agentPolicy` block that leaves out `auditRequired` now requires the audit, as the schema
  says.** Every schema declares `auditRequired` with a default of `true`, but the MCP output-port
  gateway read a missing key as `false`, so an expose with `agentPolicy: {canStore: false}` was
  still served when its audit record could not be written. Such an expose now refuses the call
  with `AuditUnavailable`, as one with `auditRequired: true` does, and the start-up notice that
  names the audit folder is printed for the same exposes. Only an explicit `auditRequired: false`
  turns the requirement off. An expose with no `agentPolicy` block is unchanged. A
  relationship that reads a table whose block requires the audit is refused when the expose
  being queried does not require it.

### Upgrade notes

- An expose whose `agentPolicy` block names other keys and leaves out `auditRequired` is refused
  when `~/.fluid/store/audit/` (or `FLUID_AUDIT_ROOT`) cannot be written, for example in a
  read-only container. Set `FLUID_AUDIT_ROOT` to a writable folder, or write
  `auditRequired: false` in the contract if the audit trail is not wanted.
