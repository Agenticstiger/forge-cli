### Added

- **A Snowflake expose's `semantics` become a Snowflake semantic view.** `fluid apply` creates
  `<TABLE>_SEMANTIC_MODEL` beside the table, so Cortex Analyst, Snowsight and
  `SELECT * FROM SEMANTIC_VIEW(...)` read the contract's model: its entities and dimensions as
  dimensions (a time dimension at its grain), its measures and its simple, ratio and derived
  metrics as metrics (a metric's filter is applied inside its aggregate), and a relationship to
  another Snowflake table of the product as a join, with that table's dimensions. `SELECT` on the
  view goes to the roles that read every table it names. A changed definition replaces the view
  and its grants, and neither that nor taking the semantics out needs `--allow-data-loss`.
  `fluid plan --tofu` names each view and who reads it.
- **`fluid verify` checks the semantic view.** A `semantic_view` dimension fails when the view is
  missing, when its tables, dimensions or metrics differ from the contract (a change made outside
  `fluid apply`), when it no longer answers (a column it reads is gone from its table), or
  when a role can query it without reading every table it names. A message names the first five
  differences, and the `--out` report lists every one under `differences`.

### Upgrade notes

- The first `fluid apply` after the upgrade creates a semantic view for every Snowflake expose
  that declares `semantics`. Some semantics a Snowflake contract could declare before, where they
  did nothing on Snowflake, are now refused by `fluid validate` and `fluid apply`, each with the
  field it names:
  - an expression outside the plain operators and built-in scalar functions (a user or system
    function, a function that asks who is querying, an aggregate in a dimension, a qualified
    name, a format string), one the parser reads otherwise than it is written (`IS TRUE`, two
    string literals side by side, a declared name read as a unit or a keyword), or one longer than
    2000 characters or nested too deeply: rewrite it over the expose's columns;
  - a dimension or measure over a column that `contract.schema` does not declare, or a metric that
    reads a name its model does not have, such as an earlier period of another metric: declare the
    column, or remove the dimension, measure or metric;
  - an `hour` or `minute` grain on a `DATE` column: use a coarser grain or a timestamp column;
  - a key or relationship column whose name holds a double quote or a control character, a view
    name another table of the product already takes, and two tables whose names differ only in
    punctuation: rename the column or the table;
  - semantics on an expose whose binding names no database, schema and table: name them;
  - a dimension or metric named like a column of its table that another expression reads
    (inside a semantic view the name hides the column): rename it;
  - a dimension, measure or metric name that is not a plain identifier (letters, digits and
    underscores, not starting with a digit), or two of them in one table under one name, ignoring
    case (which `fluid validate` only warns about): rename it;
  - a measure with a `nonAdditiveDimension`: remove the `nonAdditiveDimension` or the measure;
  - a ratio or derived metric with a `filter`: put the filter on the simple metrics it reads;
  - a relationship with `joinType: inner`, `asOf`, `sharedColumns` or `minChildren`, or one to a
    table with a validity window or outside the product: remove those settings or the
    relationship;
  - semantics on a Snowflake view or an Iceberg table: declare them on an expose bound as a
    Snowflake table;
  - semantics on a table with column restrictions or row filters, or one that joins such a
    table: such semantics are refused for now; declare them on an expose whose table carries no
    column restrictions or row filters;
  - a backslash or a control character in a description or a synonym: remove it.

  Descriptive parts the view does not carry (an owner, tags, example questions) are named by
  `fluid plan --tofu` and refused nowhere. A contract that `fluid import dbt` writes from a
  Snowflake project keeps the project's semantics, so it can hold parts from this list.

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
