### Fixed

- **The MCP output port leaves out every column that a restriction names.** `fluid mcp
  output-port serve` applies each entry of `policy.authz.columnRestrictions`, whatever its
  `access`: `sample` drops a column restricted with `deny`, `mask` or `allow`, and `query` and
  `query_sql` refuse it.
- A restriction or a `policy.privacy.masking` rule that names a nested field (`address.city`)
  restricts the top-level column that holds it. One whose column cannot be told from the
  expose's schema, and a `masking` that is no list of rules, are refused: the server does not
  start, and says what to correct.

### Upgrade notes

- Restart running MCP output ports: the contract is read when they start.
- MCP clients no longer get a column that a restriction with `mask` or `allow` names, the
  principal an `allow` names included. The port serves no masked values. A `query` over a
  measure, a dimension, a filter or an as-of join that reads such a column is refused, and so is
  `sample` on an expose with every column restricted. To serve such a column on purpose, bind a
  second expose to a table that holds what the clients may read.
- An expose with a `mask` or `allow` restriction is read as one with `deny` is: `query` sees only
  the columns `contract.schema` declares, so a measure over any other column, or one that writes
  the table's name before a column, is refused, and the table must have every declared
  column that is not restricted.
- The server does not start when a restriction or a `policy.privacy.masking` rule names a column
  that cannot be told from the expose's schema, or when `masking` cannot be read. Write the
  top-level column as the schema does, declare it, or remove a rule for a column that is gone.
  `fluid mcp output-port doctor` gives the reason too. An as-of join to an expose with such a rule
  is refused when a query uses it.
