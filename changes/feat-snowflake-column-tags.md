### Added

- **A contract column's sensitivity, labels and tags become Snowflake column tags.** For
  a Snowflake table or a Snowflake-cataloged Iceberg table, `fluid apply` sets the
  `sensitivity` of each column as the tag `FLUID_SENSITIVITY`, its `labels` as tags of
  their own, and its `tags` as the tag `FLUID_TAGS`. A column carries only what it
  declares: nothing is copied from its table or the contract. `fluid verify` reads the
  column tags back and names each column whose tag is missing or has another value. A
  column name that holds a double quote, a control character or more than 255 characters
  is refused when the column carries a tag, as are a column label that cannot become a tag
  name, a value that is not text and a value longer than 256 characters, each with what to
  change. A view, or an Iceberg table in a Glue or REST catalog, belongs to its build, so
  its columns are not tagged and the plan says so.

### Upgrade notes

- The next `fluid apply` creates the tag objects the columns need (`FLUID_SENSITIVITY` and
  the tags named by column labels) in the product's schema.
- A table label or expose label that becomes the tag `FLUID_SENSITIVITY` (for example
  `fluid-sensitivity`) is now refused, because forge writes that tag itself. Rename the
  label.
- Setting a column tag needs the same APPLY privilege on the tag that the table tags
  need.
- A build that recreates the table (`CREATE OR REPLACE`) drops its column tags, as it drops
  the table tags, until the next `fluid apply`.
- A column whose name is a plain identifier with a lower case letter (`loan_id`, `Title`) is
  not tagged. Snowflake reads an unquoted name as upper case, so a build creates `LOAN_ID`,
  and a tag set on the name as written would fail the apply that follows the build. The plan
  names such a column and its upper case spelling (`fluid validate` stays quiet, so a
  contract that applies still ships); write the column name in upper case in the contract to
  have it tagged, and until then what such a column declares is not checked. A name that is not a plain identifier (it holds a space or a dot, for
  example) is tagged as written.
- These now fail `fluid validate` and `fluid apply` where they were ignored before: a column
  label key that is not ASCII or is longer than 63 characters, a label value or the joined
  `tags` of a column over 256 characters, and a tagged column name that holds a double quote.
- `fluid verify` now checks column tags, so a product that declares them shows the tags row
  failing until the next `fluid apply` has set them.
