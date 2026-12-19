### Added

- **A contract's certification becomes the Snowflake tag `FLUID_CERTIFICATION`.** For a
  Snowflake table or view, `fluid apply` sets the tag to `certified` when the expose (else the
  product) carries the label `certification: certified`, and to `deprecated` when the expose
  (else the product) declares `lifecycle.state: deprecated`. A deprecated state wins, whatever
  the label says. A contract that declares neither gets no tag. `fluid verify` reads the tag
  back with the others, and the plan names a certification that is not applied because the
  product has no schema of its own.
- A label `certification` with a value other than `certified` is refused by `fluid validate`
  and `fluid apply`, with what to change, for a product with or without a schema of its own.
  Two spellings of the label (`certification` and `Certification`) are refused as a collision,
  as any two labels that make one tag name are.

### Upgrade notes

- On a product or an expose, the label `certification` no longer creates a tag named
  `CERTIFICATION`; a column's label of that name stays a column tag. A product applied with the
  label since it became a tag (v0.51.0) holds that tag on its warehouse, tables, views, tasks
  and streams. The next `fluid apply` plans to drop the tag and its associations and to set
  `FLUID_CERTIFICATION` instead, and the data-loss gate stops it, because dropping a tag also
  removes every assignment of it, including ones a person made. Review the plan, then run
  `fluid apply` again with `--allow-data-loss`. To keep the old tag, remove it from the state
  first (`tofu state rm`, with the address the plan shows): its associations are still removed,
  so it stays in Snowflake with nothing assigned.
- The new tag is set on tables and views only: a warehouse, a task or a stream no longer
  carries a certification. It counts toward the 50 tags a Snowflake object takes, so a table
  the new tag would take past 50 is refused.
- A label or tag that becomes the name `FLUID_CERTIFICATION` (for example `fluid-certification`)
  is now refused, because forge writes that tag itself. Rename the label.
- A label `certification` with a value other than `certified`, or one that is not text, now
  fails `fluid validate` and `fluid apply`; it was a plain tag before. A lifecycle state of
  deprecated decides the value, and the label is then not read.
- Snowflake's own tag `SNOWFLAKE.TAGS.CERTIFICATION_STATUS` is not used: setting it needs the
  application role `SNOWFLAKE.OOB_TAG_APPLY`, which forge does not require.
