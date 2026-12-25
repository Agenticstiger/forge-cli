### Fixed

- **A Snowflake product bound to schema `PUBLIC` applies.** Snowflake creates `PUBLIC`
  with every database, so forge now only names it: the module declares no
  `snowflake_schema` for it, and a state that holds one forgets it without destroying
  anything. Before, the apply tried to reset every schema parameter and failed for a role
  without account privileges. A schema with another name, a lower case `public` included,
  is written as before.

### Upgrade notes

- Apply once with this version before you run `tofu destroy` on a product bound to
  `PUBLIC`. A state that still holds the schema drops it on destroy.
- If a contract no longer names `PUBLIC` and its state still holds it, apply with
  `fluid apply`, which forgets it. A plain `tofu apply` of a generated module cannot cover
  this case.
- forge no longer touches managed access or the comment of `PUBLIC`. Values an earlier
  apply changed are not restored.
- A database whose `PUBLIC` was dropped is not given a new one. Create the schema, or bind
  the expose to a schema with another name.
- In a shared database, tags that already exist in `PUBLIC` are no longer imported. Tags
  already in the state stay managed.
