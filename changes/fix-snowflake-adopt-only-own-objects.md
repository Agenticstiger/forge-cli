### Fixed

- **On Snowflake, `fluid apply` and `fluid plan --tofu` re-attach a database, schema, table or view that already exists only when its comment names this product, and otherwise only with `--adopt-tables`.**

### Changed

- **An object that does not name this product is refused before anything is applied, naming it and the `ALTER ... SET COMMENT` statement that marks it.** `--adopt-tables` takes it over when the saved plan imports it without replacing it. A table or a view an earlier release made is recognised by the contract its comment records.
- **forge writes the product's id as the first line of the comment of each database, schema, table and view it creates (`FLUID product: <id>`).** On a table and a view the line comes before the description. A database and a schema get it when forge creates them and keep their comment after that, so one that exists is never changed.
- **The hint for an object that exists but that the applying role cannot see first asks whose it is.** If it is another product's, the hint says to give the contract's object another name; only if it is this product's does it say to grant the owner role to the role that applies.

### Upgrade notes

- The next apply that has state updates the comment of each table and view the module manages, in place. No data changes. The comment of a database or a schema that exists is not changed.
- A run that keeps no state (a fresh workspace each time) finds the databases and schemas an earlier release made without a comment, so it stops on them, naming each with the statement that marks it. Run the statements once, as a role that owns the object or may change its comment, and every later run re-attaches them. `--adopt-tables` takes a database or a schema over without marking it, so a run that keeps no state needs the flag every time until the statement has been run.
- `--adopt-tables` now applies to Snowflake: it takes over a database, schema, table or view that exists, that is not marked as this product's, and that the plan can import without replacing it.
- A database, schema, table or view made by hand, by another tool or by the earlier Snowflake provider carries no marker either: it needs the statement or `--adopt-tables`. A run that keeps no state needs the statement only once for a database or a schema, but it needs the flag on every run, because the flag does not mark them.
- Taking ownership of a container with `--adopt-shared-container` now also needs `--adopt-tables`, because the container carries no marker for this product.

### Known issues

- The marker is a comment line. It tells products apart and does not prove who wrote it: a role that can create or comment on objects in a schema can write it, so grant those rights in a shared schema only to the products that share it.
- A task, a row access policy or a tag is adopted when the database and the schema around it are this product's (marked, or taken over with the flag). It is not reviewed itself.
- Setting the comment needs ownership of the object, or the MODIFY or APPLY COMMENT privilege on it, as Snowflake's documentation lists them. The statements the refusal prints fail for a role without it.
- A build that creates a table or a view again drops its comment, and the marker with it. A run that keeps no state then needs the statement or `--adopt-tables` until an apply that has the state writes the marker again: keep the state with `--state-backend`.
- Changing the contract's `id` makes the objects marked with the old one another product's: they need the statements or `--adopt-tables`. In a run that keeps no state, run the statement once for a database or a schema; the flag would be needed every time.
- A database or a schema forge made keeps the comment it has: if another role clears it or writes another marker there, an apply does not restore it.
