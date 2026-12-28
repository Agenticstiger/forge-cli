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
- Before you move a contract out of `PUBLIC`, apply it once with this version while it still
  names `PUBLIC`: the module then forgets the schema itself. Afterwards only `fluid apply`
  covers a state that still holds it, not a plain `tofu apply`. If a plan still shows the
  `snowflake_schema` of `PUBLIC` as destroyed, do not pass `--allow-data-loss`: take its
  address out of the state with `tofu state rm`.
- forge no longer touches managed access or the comment of `PUBLIC`. Values an earlier
  apply changed are not restored.
- A database whose `PUBLIC` was dropped is not given a new one. Create the schema, or bind
  the expose to a schema with another name.
- In a shared database, tags that already exist in `PUBLIC` are no longer imported. Tags
  already in the state stay managed.
- Two products can now both have `PUBLIC` of one database as their own. They can then hold the
  same `USAGE` grant, so that removing a reader in one takes it from both, and after a lost
  state the product that creates the database takes over tags that already exist there. Set
  `packaging.containers.schema` to `shared` on a product in a database that another product
  creates.
