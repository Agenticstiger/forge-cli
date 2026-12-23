### Added

- **A Snowflake expose's `semantics` become a Snowflake semantic view.** `fluid apply` creates
  `<TABLE>_SEMANTIC_MODEL` beside the table, so Cortex Analyst, Snowsight and
  `SELECT * FROM SEMANTIC_VIEW(...)` read the contract's model: its entities and dimensions as
  dimensions (a time dimension at its grain), its measures and its simple, ratio and derived
  metrics as metrics (a metric's filter is applied inside its aggregate), and a relationship to
  another Snowflake table of the product as a join, with that table's dimensions. `SELECT` on the
  view goes to the roles that read every table it names. A changed definition replaces the view
  and its grants, and neither that nor taking the semantics out needs `--allow-data-loss`.
  `fluid plan --tofu` names each view and who reads it. The text of a semantic view (its
  comment and its synonyms) is masked. A measure that takes `count` over `*` counts the rows.
- **`fluid verify` checks the semantic view.** A `semantic_view` dimension fails when the view is
  missing, when its tables, dimensions or metrics differ from the contract (a change made outside
  `fluid apply`), when it no longer answers (a column it reads is gone from its table), or
  when a role can query it without reading every table it names. A message names the first five
  differences, and the `--out` report lists every one under `differences`.

### Upgrade notes

- The deploy role needs `CREATE SEMANTIC VIEW` on each schema that holds a table that gets a
  semantic view. A role that creates the schema owns it and has the privilege; grant it to a role
  that only creates tables in a schema it does not own. Without it the apply stops after the
  tables.
- The first `fluid apply` after the upgrade creates a semantic view for each Snowflake expose
  whose `semantics` can be written as one. A table whose semantics cannot gets no view, and
  nothing else changes for it: the table, its grants and the rest of the apply are as before.
  `fluid plan --tofu` and `fluid apply` name the table, the reason and what to change, and
  `fluid validate` prints the same as a note, which `--strict` does not fail on. A view that
  joins such a table is not written either, so no view holds a part of what the contract says.
- A table gets no view when its semantics:
  - hold an expression outside the plain operators and a closed list of built-in scalar
    functions (`TO_CHAR`, `TO_NUMBER`, `TO_TIMESTAMP`, `REGEXP_REPLACE`, `LPAD`, `MD5` and a
    path such as `payload:city` are not on it), one that reads otherwise than it is written, one
    longer than 2000 characters, or one that holds what looks like a secret or matches a
    credential of the contract or of the environment (the text of a secret as a literal, a token,
    a number that is a password, or a comparison of a column named like a credential with a value);
  - read a column that `contract.schema` does not declare or a metric the model does not have,
    or take anything but `count` over `*`;
  - take `sum`, `avg`, `median` or `percentile` over anything that is not known to be a number.
    A number is a number column or literal, a `CAST` or `TRY_CAST` to a number type, `LENGTH`,
    `POSITION`, `CHARINDEX`, `EXTRACT`, a date part such as `YEAR`, `DATEDIFF`, `TIMESTAMPDIFF`,
    a date minus a date, arithmetic and number functions whose operands are all numbers, or a
    `CASE`, `COALESCE`, `IFF`, `NVL2`, `DECODE`, `GREATEST` or `LEAST` whose values all are, or
    `NULLIF` of one. So `sum` over `status = 'open'` gives no view, and `sum` over
    `CASE WHEN status = 'open' THEN 1 ELSE 0 END` gives one;
  - give a time dimension a grain over anything that is not known to be a date, timestamp or
    time value that takes it: a column of such a type, `CAST`, `TRY_CAST` or `::` to one,
    `TO_DATE`, `LAST_DAY`, `CURRENT_DATE`, `CURRENT_TIMESTAMP`, `DATE_TRUNC`, `DATEADD` or
    `NULLIF` of one, a date plus a number, or a `CASE`, `COALESCE`, `IFF`, `NVL2`, `DECODE`,
    `GREATEST` or `LEAST` whose values are all of one such kind. A date takes no hour or minute,
    also not through a cast, and a time takes no other grain;
  - use a name that is no plain identifier, one name twice, or the name of a column another
    expression reads;
  - ask for what a semantic view does not hold: a `nonAdditiveDimension`, a `filter` on a ratio
    or derived metric, or a relationship other than a plain left join to another Snowflake table
    of the product that has no validity window;
  - stand on a Snowflake view or an Iceberg table, on a table with column restrictions or row
    filters, on one that another expose with `semantics` is bound to as well, or on one whose
    view name or keys cannot be written;
  - hold a backslash or a control character in a description or a synonym.
- `fluid apply` stops when it would drop a view that an earlier apply created for one of these
  reasons, or because its table now has column restrictions or row filters. The message names
  the view, says that it and the grants on it would go and that nothing was changed, and gives
  the reason. Correct what it names, or take the `semantics` out, which drops the view when no
  other expose on that table has `semantics`. `fluid plan --tofu` says that the apply will stop.
  `fluid verify` expects no view for a table that gets none.

### Known issues

- A new column of a table that already exists, declared in the same change as a dimension, a
  measure or a key that reads it, stops `fluid apply`. The module is applied before the build
  adds the column, so Snowflake refuses the new semantic view (`invalid identifier`) after the
  old one is dropped. After such a run the view and the grants on it are gone, the build has not
  run, and later runs stop the same way. To go on, take out what reads the column, keep the
  column, and apply with the build (`fluid apply --mode amend-and-build`): the view and its
  grants come back, and the build adds the column. Then add what reads it and apply again.
  To avoid the stop, declare the column alone, apply with the build, and add what reads it in a
  second change.
- An expression that Snowflake itself refuses, such as `DATE_TRUNC` over a text column in a
  dimension without a grain, stops the apply: correct it, or take it out.
- Where the OpenTofu state no longer holds a semantic view, `fluid apply` does not adopt it. A
  view that the module does not write is neither changed nor dropped, so drop it by hand if it
  is not wanted. A view that the module does write exists already under its name, so the apply
  fails when it creates it: drop the view by hand and apply again. The masking and row access
  policies of its tables still apply to whoever reads it.
