### Changed

- **What an `agentPolicy` block leaves out now counts as FLUID says, in every
  `fluidVersion`.** Without `canStore: true`, AI systems may not store the data. Without
  `canReason: true`, they may not reason over it in several steps. Without
  `retentionPolicy.requireDeletion: false`, the data has to be deleted. Forge read a missing
  word the other way round, though the schema has declared these defaults since 0.7.1. An
  expose without the block is read as before. Forge enforces none of the three:
  - `fluid validate` warns when a block keeps data for some days without `canStore: true`, or
    allows the use case `reasoning` without `canReason: true`.
  - `fluid mcp output-port serve` says at start what may not be stored and what has to be
    deleted, and the `describe` tool sends the three answers as `agentPolicyHints`, each marked
    as the contract's or as FLUID's default.
  - A Databricks Genie space is told not to store the data and not to reason over it in
    several steps.
  - `fluid diff` reports a permission as taken away when a block that does not give it is
    added, and as given when such a block is removed.
  - A text for a word that nobody wrote says so, and names FLUID's default.

### Upgrade notes

- Write `canStore: true` where storing is allowed, `canReason: true` where reasoning in several
  steps is allowed, and `requireDeletion: false` under `retentionPolicy` where the data may be
  kept.
- A Databricks Genie space of a product whose block leaves out `canStore` and `canReason` gets
  two more sentences in its instructions at the next `fluid apply`.
- **Breaking: `fluid validate --strict` now fails** for a block that says
  `retentionPolicy.maxRetentionDays` above 0 without `canStore: true`, or lists `reasoning` in
  `allowedUseCases` without `canReason: true`. Write the word, or take the days or the use case
  away.
- **Breaking: `fluid diff --fail-on-breaking` can now stop** where a block that does not give a
  permission is added, or where `canStore: true` or `canReason: true` is taken out.
