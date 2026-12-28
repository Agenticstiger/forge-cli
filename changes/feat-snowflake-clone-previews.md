### Added

- **`fluid preview create|list|destroy|sweep` makes private Snowflake copies of a product, one per
  pull request.** `create --pr <n> --from-env <env>` clones each schema the product owns into a new
  TRANSIENT database `<SOURCE>__PR_<n>` (retention 0, tagged `FLUID_PREVIEW`, `FLUID_PREVIEW_PR`,
  `FLUID_PREVIEW_SOURCE` and `FLUID_PREVIEW_EXPIRES_AT` as it is created), revokes every grant the
  copy carries, from every role, and checks that none is left: on the database, its schemas, tables
  and views, functions, procedures, stages, sequences, file formats, streams, tasks, alerts, pipes,
  semantic views, secrets, tags, and masking and row access policies. A `--reviewer-role` then gets
  USAGE on the preview, and SELECT only on the objects whose source it can already read, so it reads
  what it reads on the source and no more: masks and row filters are cloned and stay enforced.
  `create` holds back SELECT on an object where it cannot confirm that the copy matches the source
  as it is now: the role that runs `create` must own both, the policies of both and, for a view, the
  text of both must be equal, the copy must not have a column that the source no longer has, and the
  source must carry the masking policies and the row access policy that `apply` attaches for the
  column restrictions and row filters of the contract (a build that makes a table again leaves it
  without them until the next `apply`). No policy or view may be one that can answer differently in
  the preview with the same text, and `create` must be able to account for every policy and tag on
  both. It cannot where Snowflake shows that role a placeholder in place of a policy's or a tag's
  name or, unless the role holds APPLY MASKING POLICY and APPLY ROW ACCESS POLICY on the account,
  where an object, its columns, its schema or its database carries a tag other than those `apply`
  and `create` set in the product's tag home to say whose the object is (`FLUID_PRODUCT_ID`,
  `FLUID_OWNER_TEAM` and the like). `FLUID_CLASSIFICATION`, `FLUID_SENSITIVITY`, `FLUID_TAGS` and
  the tags made from labels are not among those. A policy or view that can answer differently is a
  policy that names a table without its database (in the preview that is the copy, as old as the
  preview), a view that also asks who is reading (`CURRENT_ROLE`), and either of them when it asks
  for a tag, the current database or a database role, calls a function forge does not know as one of
  Snowflake's, or cannot be read. While one object cannot be confirmed to match, no view of the
  preview gets SELECT. `create` and `list` name each object held back, with the reason. To let
  reviewers read one held back for the text of a policy or view, write the database of every table
  there on the source (`LIBRARY.ACCESS.MEMBERS`, not `ACCESS.MEMBERS`), then run `destroy` and
  `create`: `--reuse` keeps the copies it has. A `create` that fails after its first change revokes
  again what the preview carries, USAGE on its database and schemas first, and reads it back. Its
  error then says that only the running role can read the preview or, when a grant is left or cannot
  be checked, names the preview that a role given access before may still read and says to run
  `destroy`. The record, `.fluid/previews/<product>/pr-<n>.json`, says that the privacy step failed.
  `create` refuses a contract that no longer binds a database or schema of the pull request's
  earlier preview: run `destroy` first. `destroy` and `sweep --expired` drop a database only when
  the guard holds, read live: the preview tags in the product's tag home, the `<SOURCE>__PR_<n>`
  name, TRANSIENT, and not a source database. Snowflake refuses to drop a database whose tag carries
  a masking policy of another database. Both commands then revoke every grant on the preview
  database, take the policy off the preview's own tag and drop it, or name the tag and the statement
  to run when the role may not. `create` refuses to make a preview when it can see that this role
  could not drop it. `create` refuses ACCOUNTADMIN, ORGADMIN and SECURITYADMIN, and, unless
  `--allow-governance-role`, a role with account-level APPLY MASKING POLICY, APPLY ROW ACCESS POLICY
  or APPLY TAG. It writes nothing outside the preview: when the four preview tags are missing from
  the product's tag home, it refuses and prints the `CREATE TAG` statements to run once. Plans,
  applies and builds against a preview are not part of this release.

### Upgrade notes

- **Environment names of the form `pr-<number>` are reserved for previews; rename such an
  environment.** An environment named `pr-<number>`, in any case and with or without an
  overlay file of that name, including one passed by a tool that runs fluid, is refused by
  every command that reads a contract for an environment, with `contract_env_reserved`, and
  by `fluid generate ci --fluid-env-default`. Before, an `--env pr-7` with no overlay loaded
  the base contract and the databases it binds.
- **Write a global option in full: `fluid --log-level DEBUG plan ...`, not `fluid --log-l DEBUG`.**
  A shortened global option before the command is refused now. Python 3.10 and 3.11 compared a
  command's own options with the global ones too, so `--pr 7` was refused as short for
  `--provider`, `--project` or `--profile`.

### Known issues

- A preview clones the schemas the product owns. A product bound to a shared or pooled
  database or schema cannot be previewed, and objects in schemas the contract does not bind
  are not copied.
- A product bound to a schema named PUBLIC cannot be previewed: every new database has one from
  the start. `create` refuses it from the contract itself, before it asks Snowflake anything.
- A cloned view, task or procedure keeps its text: one that names the source database reads
  (or writes) the source. `create` lists the views that do. Tasks are cloned suspended.
- A semantic view is cloned with its schema and still reads the source's tables, so a change made
  in the preview does not show in it: `create` and `list` name it. Reviewers get no SELECT on it.
- Where `create` cannot read or revoke a grant on a function, a procedure, a stage or another object
  of a schema of the preview, reviewers get no USAGE on that schema, and `create` and `list` say
  why.
- A grant of another role on a kind of object not listed above, such as a model, a Git repository or
  a policy that is neither a masking nor a row access policy, is not revoked if Snowflake copies the
  object with its schema.
- An object of the preview that the running role cannot see at all, because another role owns it and
  the running role holds no privilege on it, is in no list: `create` can neither name it nor revoke
  a grant on it.
- `create` reads every object of the preview, and each table and view on the source as well. With
  `--reviewer-role` that takes a few seconds per table, so a schema with hundreds of tables takes
  many minutes. It also reads every grant the running role holds, so with a role that holds many
  grants it takes minutes even for a small product: for about 14 objects and about 3,000 grants,
  296 seconds in the statements when measured, 247 of them in the one that lists the grants.
- The preview's copies of masking and row access policies are owned by the role that owns
  them in the source. When that is the running role, `create` warns: that role could change
  them in the preview.
- External functions, and functions and procedures with an external access integration, are
  cloned and still call the same endpoint; `create` lists them.
- Without the preview's record (a fresh checkout), `create` cannot know of a preview database whose
  source the contract no longer binds. That database keeps its grants until `destroy` or `sweep`
  runs with a contract that still binds the source.
- A role that owns the preview can read it too. When the running role holds such a role, `create`
  does not count it in saying that only the running role can read the preview.
- A preview is the source as it was when it was made. A policy or a grant changed on the
  source afterwards is not followed: `create --reuse` checks again, and a reviewer keeps SELECT
  only on objects whose copy still matches.
- A clone carries no storage lifecycle policy, so the copy of a table with `lifecycle.expire: true`
  keeps the rows that the source deletes. With `--reviewer-role`, `create` and `list` name such a
  table.
- A reviewer gets no SELECT in a schema whose tags differ from its source's, nor at all when the
  source database carries tags of its own: a tag-based policy that hangs on them would not apply
  in the preview.
- Snowflake does not tell a role without the account's APPLY privileges that a masking policy hangs
  on a tag. Do not hang one on a tag that only says whose an object is (`FLUID_PRODUCT_ID` and the
  like): `create` does not see it when that role runs it.
- To let reviewers read an object that carries a governance tag, run `create` as a role that owns
  the product's objects and also holds APPLY MASKING POLICY and APPLY ROW ACCESS POLICY on the
  account, with `--allow-governance-role`, or let them read the source.
