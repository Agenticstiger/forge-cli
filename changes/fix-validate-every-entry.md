### Fixed

- **A workspace run, a publish and the MCP tool check what `fluid validate <contract>` checks.**
  `fluid validate` over a workspace, the check `fluid datamesh-manager publish` makes first and
  the `validate_contract` MCP tool ran the schema check only. They reported a contract valid that
  `fluid validate <contract>` and `fluid apply` refuse, for a grant no binding can apply, say.
  They run the contract rules and the plugin checks now. The MCP tool reads no other file of the
  workspace and looks up no host name, and a warning names what that leaves unchecked.

### Upgrade notes

- A workspace run of `fluid validate`, and `fluid datamesh-manager publish` with
  `--validation-mode strict`, now fail for a contract that `fluid validate <contract>` refuses.
  Run that command on the contract, where the publish runs, to see the findings: a few depend on
  the environment variables there, such as `DATABRICKS_WAREHOUSE_ID`.
